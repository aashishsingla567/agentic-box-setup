"""Unit tests for devbox.startup mount safety, monitoring, health checks, and resume."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import devbox.startup as s

CFG = {
    'user': 'dev',
    'uid': 1000,
    'home': '/home/dev',
    'backing': '/home/.ecryptfs/dev/.Private',
    'locked_home': '/var/lib/agentic-startup/locked-homes/dev',
    'connectivity_url': 'https://control.example',
}


def mounted(source='/home/dev/.Private', fs='ecryptfs', device='0:45', inode=17):
    entries = [dict(id=41, device=device, root='/', target='/home/dev', options=['rw'], fstype=fs, source=source)]

    def stat(path):
        return NS(
            st_dev=os.makedev(0, 45) if path == CFG['home'] and fs == 'ecryptfs' else os.makedev(8, 2),
            st_ino=inode if path == CFG['home'] else 17,
            st_uid=1000,
        )

    return entries, stat


def completed(code=0, out=''):
    return subprocess.CompletedProcess([], code, out, '')


class MountSafety(unittest.TestCase):
    def test_matching_inode_and_backing_required(self):
        entries, stat = mounted()
        self.assertTrue(s.inspect_home(CFG, entries, stat)['verified'])
        entries, stat = mounted(inode=18)
        self.assertEqual(s.inspect_home(CFG, entries, stat)['state'], 'wrong-mount')
        entries, stat = mounted(source='/different/source')
        self.assertFalse(s.inspect_home(CFG, entries, stat)['verified'])

    def test_wrong_filesystem_never_unlocked(self):
        entries, stat = mounted(fs='ext4')
        self.assertFalse(s.inspect_home(CFG, entries, stat, lambda p: NS(f_flag=0))['verified'])

    def test_hidden_home_without_mount_is_locked(self):
        _, stat = mounted()
        state = s.inspect_home(CFG, [], stat)
        self.assertEqual(state['state'], 'locked')
        self.assertFalse(state['protected'])

    def test_locked_bind_must_be_readonly(self):
        entries, stat = mounted(fs='ext4', device='8:2')
        entries[0]['root'] = CFG['locked_home']
        self.assertTrue(s.inspect_home(CFG, entries, stat, lambda p: NS(f_flag=os.ST_RDONLY))['protected'])
        self.assertFalse(s.inspect_home(CFG, entries, stat, lambda p: NS(f_flag=0))['protected'])

    def test_ro_encrypted_home_rejected(self):
        entries, stat = mounted()
        entries[0]['options'] = ['ro']
        self.assertFalse(s.inspect_home(CFG, entries, stat)['verified'])

    def test_mountinfo_escaped_paths(self):
        entries = s.mount_entries('42 1 0:45 / /home/dev\\040box rw - ecryptfs /home/dev\\040box/.Private rw\n')
        self.assertEqual(entries[0]['target'], '/home/dev box')

    def test_locked_reconcile_does_not_touch_user_manager(self):
        with patch.object(s, 'inspect_home', return_value={'verified': False, 'state': 'locked'}), \
                patch.object(s, 'userctl') as ctl:
            self.assertFalse(s.reconcile(CFG)['started'])
            ctl.assert_not_called()

    def test_reconcile_rechecks_mount_and_never_restarts(self):
        with patch.object(s, 'inspect_home', side_effect=[{'verified': True}, {'verified': False}]), \
                patch.object(s, 'userctl', return_value=completed()) as ctl:
            self.assertEqual(s.reconcile(CFG)['reason'], 'home-changed')
            self.assertEqual(ctl.call_count, 1)
        with patch.object(s, 'inspect_home', return_value={'verified': True}), \
                patch.object(s, 'userctl', return_value=completed()) as ctl:
            for _ in range(2):
                self.assertTrue(s.reconcile(CFG)['started'])
            self.assertNotIn('restart', str(ctl.call_args_list))
            self.assertEqual(ctl.call_count, 4)

    def test_manager_failure_is_retryable(self):
        with patch.object(s, 'inspect_home', return_value={'verified': True}), \
                patch.object(s, 'userctl', return_value=completed(1)):
            self.assertEqual(s.reconcile(CFG)['reason'], 'user-manager-unavailable')

    def test_guard_never_covers_active_encrypted_home(self):
        with patch.object(s.os, 'geteuid', return_value=0), \
                patch.object(s, 'inspect_home', return_value={'verified': True}), \
                patch.object(s, 'run') as run:
            s.prepare_locked(CFG)
            run.assert_not_called()

    def test_guard_refuses_unknown_mount(self):
        with patch.object(s.os, 'geteuid', return_value=0), \
                patch.object(s, 'inspect_home', return_value={'verified': False}), \
                patch.object(s, 'mount_entries', return_value=[{'target': CFG['home']}]), \
                patch.object(s, 'run') as run:
            with self.assertRaises(RuntimeError):
                s.prepare_locked(CFG)
            run.assert_not_called()


class MonitorRecovery(unittest.TestCase):
    def test_manager_restart_reconciles_without_home_transition(self):
        monitor = s.MountReconciler()
        home = {'verified': True, 'mount_id': 41}
        with patch.object(s, 'reconcile', return_value={'started': True, 'reason': 'queued'}) as reconcile:
            monitor.tick(CFG, home, 'manager-one', 0)
            monitor.tick(CFG, home, 'manager-one', 15)
            self.assertEqual(reconcile.call_count, 1)
            monitor.tick(CFG, home, 'manager-two', 30)
            self.assertEqual(reconcile.call_count, 2)

    def test_retry_manager_failure_and_stop_on_mount_loss(self):
        monitor = s.MountReconciler()
        home = {'verified': True, 'mount_id': 41}
        results = [{'started': False, 'reason': 'user-manager-unavailable'}, {'started': True, 'reason': 'queued'}]
        with patch.object(s, 'reconcile', side_effect=results) as reconcile, \
                patch.object(s, 'stop_workspace') as stop:
            monitor.tick(CFG, home, 'manager', 0)
            monitor.tick(CFG, home, 'manager', 15)
            self.assertEqual(reconcile.call_count, 1)
            monitor.tick(CFG, home, 'manager', 30)
            self.assertEqual(reconcile.call_count, 2)
            monitor.tick(CFG, {'verified': False}, 'manager', 45)
            stop.assert_called_once_with(CFG)
            monitor.tick(CFG, {'verified': False}, 'manager', 60)
            stop.assert_called_once()


class Health(unittest.TestCase):
    def test_locked_checks_never_read_credentials_or_probe_apps(self):
        with patch.object(s, 'inspect_home', return_value={'verified': False, 'state': 'locked', 'recovery': 'unlock'}), \
                patch.object(s, 'tailnet_probe', return_value={'state': 'online'}), \
                patch.object(s, 'proxy_probe') as proxy, \
                patch.object(s, 'http_status') as http:
            self.assertEqual(s.checks(CFG)['state'], 'locked')
            proxy.assert_not_called()
            http.assert_not_called()

    def base_checks(self, proxy='ready', tunnel='edge-connected', online='online'):
        return (
            patch.object(s, 'inspect_home', return_value={'verified': True, 'state': 'unlocked'}),
            patch.object(s, 'tailnet_probe', return_value={'state': online}),
            patch.object(s, 'proxy_probe', return_value={'state': proxy}),
            patch.object(s, 'tunnel_probe', return_value={'state': tunnel, 'external_authenticated_ui': 'unverified'}),
            patch.object(s, 'http_status', return_value=(200, b'')),
            patch.object(s, 'userctl', return_value=completed(out='active\n')),
        )

    def test_functional_ready_does_not_claim_external_verification(self):
        a, b, c, d, e, f = self.base_checks()
        with a, b, c, d, e, f:
            state = s.checks(CFG)
            self.assertEqual(state['state'], 'ready')
            self.assertEqual(state['remote']['external_authenticated_ui'], 'unverified')

    def test_failed_proxy_or_network_does_not_restart_services(self):
        for kwargs in [{'proxy': 'unavailable'}, {'online': 'offline'}, {'tunnel': 'unavailable'}]:
            a, b, c, d, e, f = self.base_checks(**kwargs)
            with a, b, c, d, e, f as ctl:
                self.assertEqual(s.checks(CFG)['state'], 'degraded')
                self.assertNotIn('restart', str(ctl.call_args_list))

    def test_expiry_under_24_hours_warns(self):
        expiry = (s.dt.datetime.now(s.dt.timezone.utc) + s.dt.timedelta(hours=12)).isoformat()
        payload = {'BackendState': 'Running', 'Self': {'Online': True, 'KeyExpiry': expiry}}
        with patch.object(s, 'run', return_value=completed(out=json.dumps(payload))):
            self.assertTrue(s.tailnet_probe()['expiry_warning'])
        payload['Self']['KeyExpiry'] = None
        with patch.object(s, 'run', return_value=completed(out=json.dumps(payload))):
            self.assertFalse(s.tailnet_probe()['expiry_warning'])

    def test_proxy_response_and_credentials_are_not_returned(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / '.config/environment.d'
            p.mkdir(parents=True)
            p.joinpath('cliproxy.conf').write_text('CLIPROXY_API_KEY=sentinel-do-not-log\n')
            with patch.object(s, 'http_status', return_value=(401, b'sentinel-do-not-log')):
                result = s.proxy_probe({**CFG, 'home': folder})
                self.assertNotIn('sentinel', json.dumps(result))
                self.assertEqual(result['state'], 'unavailable')


class MountedHomeSafety(unittest.TestCase):
    def setup_mount(self):
        cfg = {
            **CFG,
            'home_policy': 'mounted',
            'mount_identity': {
                'target': '/',
                'root': '/',
                'fstype': 'ext4',
                'uuid_path': '/dev/disk/by-uuid/fixture',
                'home_inode': 17,
            },
        }
        entry = dict(id=10, target='/', root='/', fstype='ext4', source='/dev/mapper/root', device='253:0', options=['rw'])

        def stat(path):
            return NS(st_dev=os.makedev(253, 0), st_rdev=os.makedev(253, 0), st_ino=17, st_uid=1000)

        return cfg, entry, stat

    def test_root_filesystem_home_is_supported(self):
        cfg, entry, stat = self.setup_mount()
        self.assertTrue(s.inspect_home(cfg, [entry], stat)['verified'])

    def test_wrong_filesystem_root_inode_or_device_rejected(self):
        cfg, entry, stat = self.setup_mount()
        for key, value in [('root', '/different'), ('fstype', 'btrfs'), ('device', '8:1'), ('options', ['ro'])]:
            with self.subTest(key=key):
                self.assertFalse(s.inspect_home(cfg, [{**entry, key: value}], stat)['verified'])
        cfg['mount_identity']['home_inode'] = 99
        self.assertFalse(s.inspect_home(cfg, [entry], stat)['verified'])

    def test_unexpected_nested_mount_does_not_fall_back_to_root(self):
        cfg, entry, stat = self.setup_mount()
        nested = {**entry, 'id': 11, 'target': '/home/dev', 'device': '8:1'}
        self.assertFalse(s.inspect_home(cfg, [entry, nested], stat)['verified'])

    def test_missing_uuid_and_guard_fail_closed(self):
        cfg, entry, stat = self.setup_mount()
        with patch.object(s, 'inspect_home', return_value={'verified': False}), \
                patch.object(s.os, 'geteuid', return_value=0), \
                patch.object(s, 'run') as run:
            with self.assertRaises(RuntimeError):
                s.prepare_locked(cfg)
            run.assert_not_called()

        def missing(path):
            raise FileNotFoundError()

        self.assertFalse(s.inspect_home(cfg, [entry], missing)['verified'])

    def test_no_workspace_selected_never_starts_apps(self):
        cfg, entry, stat = self.setup_mount()
        cfg['components'] = ['ssh', 'health']
        with patch.object(s, 'userctl') as ctl:
            self.assertEqual(s.reconcile(cfg)['reason'], 'workspace-not-configured')
            ctl.assert_not_called()
        with patch.object(s, 'reconcile') as reconcile, patch.object(s, 'stop_workspace') as stop:
            monitor = s.MountReconciler()
            monitor.tick(cfg, {'verified': True, 'mount_id': 10}, 'manager', 0)
            monitor.tick(cfg, {'verified': False}, 'manager', 15)
            reconcile.assert_not_called()
            stop.assert_not_called()

    def test_configured_ports_used_in_health_probes(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / '.config/environment.d'
            path.mkdir(parents=True)
            (path / 'cliproxy.conf').write_text('CLIPROXY_API_KEY=private\n')
            with patch.object(s, 'http_status', return_value=(200, b'{"data":[{}]}')) as http:
                self.assertEqual(s.proxy_probe({**CFG, 'home': temp, 'proxy_port': 9317})['state'], 'ready')
                self.assertEqual(http.call_args.args[0], 'http://127.0.0.1:9317/v1/models')


class ResumeOrchestration(unittest.TestCase):
    def test_resume_locked_non_tty_refuses_unlock_and_does_not_reconcile(self):
        buf = io.StringIO()
        with patch.object(s, 'inspect_home', return_value={'verified': False, 'state': 'locked', 'protected': True}), \
                patch.object(s.os, 'geteuid', return_value=1000), \
                patch.object(s.sys.stdin, 'isatty', return_value=False), \
                patch.object(s.subprocess, 'run') as sub_run, \
                patch.object(s, 'reconcile') as rec, \
                patch.object(s, 'tailnet_probe', return_value={'state': 'offline'}), \
                patch('sys.stdout', buf):
            result = s.resume(CFG, wait_seconds=0, as_json=True)
        sub_run.assert_not_called()
        rec.assert_not_called()
        self.assertFalse(result['ready'])
        self.assertFalse(result['unlocked'])
        self.assertEqual(result['reconcile']['reason'], 'tty-required')
        self.assertEqual(json.loads(buf.getvalue())['reconcile']['reason'], 'tty-required')

    def test_resume_locked_tty_unlocks_reconciles_and_waits_for_proxy_and_t3(self):
        inspect_seq = [
            {'verified': False, 'state': 'locked', 'protected': True},
            {'verified': True, 'state': 'unlocked', 'mount_id': 41},
        ]
        checks_seq = [
            {
                'timestamp': '2026-12-02T00:00:00+00:00',
                'user': 'dev',
                'home': {'verified': True, 'state': 'unlocked'},
                'proxy': {'state': 'unavailable'},
                't3': {'state': 'unavailable'},
                'tailnet': {'state': 'online'},
                'remote': {'state': 'edge-connected', 'external_authenticated_ui': 'unverified'},
                'network': {'state': 'reachable'},
                'state': 'starting',
                'recovery': [],
            },
            {
                'timestamp': '2026-12-02T00:00:02+00:00',
                'user': 'dev',
                'home': {'verified': True, 'state': 'unlocked'},
                'proxy': {'state': 'ready', 'model_count': 2},
                't3': {'state': 'ready'},
                'tailnet': {'state': 'online'},
                'remote': {'state': 'edge-connected', 'external_authenticated_ui': 'unverified'},
                'network': {'state': 'reachable'},
                'state': 'ready',
                'recovery': [],
            },
        ]
        buf = io.StringIO()
        with patch.object(s, 'inspect_home', side_effect=inspect_seq), \
                patch.object(s.os, 'geteuid', return_value=1000), \
                patch.object(s.sys.stdin, 'isatty', return_value=True), \
                patch.object(s.subprocess, 'run', return_value=completed(0)) as sub_run, \
                patch.object(s, 'reconcile', return_value={'started': True, 'reason': 'queued'}) as rec, \
                patch.object(s, 'checks', side_effect=checks_seq), \
                patch.object(s, 'userctl', return_value=completed(0, '')), \
                patch.object(s.shutil, 'which', return_value=None), \
                patch.object(s.time, 'sleep') as sleep_fn, \
                patch('sys.stdout', buf):
            result = s.resume(CFG, wait_seconds=10, as_json=False)
        sub_run.assert_called_once_with(['/usr/bin/ecryptfs-mount-private'], cwd='/', check=False)
        rec.assert_called_once_with(CFG)
        sleep_fn.assert_called_once()
        self.assertTrue(result['unlocked'])
        self.assertTrue(result['local_ready'])
        self.assertTrue(result['ready'])
        self.assertIn('READY:', buf.getvalue())

    def test_resume_recovers_safe_failed_oneshot_timers_only_when_online(self):
        ready_check = {
            'timestamp': '2026-12-02T00:00:00+00:00',
            'user': 'dev',
            'home': {'verified': True, 'state': 'unlocked'},
            'proxy': {'state': 'ready', 'model_count': 1},
            't3': {'state': 'ready'},
            'tailnet': {'state': 'offline'},
            'remote': {'state': 'unverified', 'external_authenticated_ui': 'unverified'},
            'network': {'state': 'reachable'},
            'state': 'degraded',
            'recovery': [],
        }
        failed_out = (
            'tailnet-renew.service   loaded failed failed Renew OIDC tailnet node auth\n'
            'agentic-health.service  loaded failed failed Check agentic machine boot readiness\n'
            't3code.service          loaded failed failed T3 Code\n'
        )

        def fake_userctl(cfg, *args):
            if args[:2] == ('list-units', '--state=failed'):
                return completed(0, failed_out)
            return completed(0, '')

        with patch.object(s, 'inspect_home', return_value={'verified': True, 'state': 'unlocked'}), \
                patch.object(s, 'reconcile', return_value={'started': True, 'reason': 'queued'}), \
                patch.object(s, 'checks', return_value=ready_check), \
                patch.object(s, 'userctl', side_effect=fake_userctl) as ctl, \
                patch.object(s.shutil, 'which', return_value=None), \
                patch('sys.stdout', io.StringIO()):
            result = s.resume(CFG, wait_seconds=0, recover_timers=True, as_json=True)
        self.assertEqual(result['recovered_units'], ['tailnet-renew.service', 'agentic-health.service'])
        calls = [c.args[1:] for c in ctl.call_args_list]
        self.assertIn(('reset-failed', 'tailnet-renew.service'), calls)
        self.assertIn(('--no-block', 'start', 'tailnet-renew.service'), calls)
        self.assertNotIn(('reset-failed', 't3code.service'), calls)

        offline_check = {**ready_check, 'network': {'state': 'unverified'}, 'tailnet': {'state': 'offline'}}
        with patch.object(s, 'inspect_home', return_value={'verified': True, 'state': 'unlocked'}), \
                patch.object(s, 'reconcile', return_value={'started': True, 'reason': 'queued'}), \
                patch.object(s, 'checks', return_value=offline_check), \
                patch.object(s, 'userctl', side_effect=fake_userctl) as ctl_off, \
                patch.object(s.shutil, 'which', return_value=None), \
                patch('sys.stdout', io.StringIO()):
            offline_result = s.resume(CFG, wait_seconds=0, recover_timers=True, as_json=True)
        self.assertEqual(offline_result['recovered_units'], [])
        off_calls = [c.args[1:] for c in ctl_off.call_args_list]
        self.assertFalse(any(args[0] == 'reset-failed' for args in off_calls))

    def test_resume_includes_t3_status_summary_when_cli_present(self):
        ready_check = {
            'timestamp': '2026-12-02T00:00:00+00:00',
            'user': 'dev',
            'home': {'verified': True, 'state': 'unlocked'},
            'proxy': {'state': 'ready', 'model_count': 1},
            't3': {'state': 'ready'},
            'tailnet': {'state': 'online'},
            'remote': {'state': 'edge-connected', 'external_authenticated_ui': 'unverified'},
            'network': {'state': 'reachable'},
            'state': 'ready',
            'recovery': [],
        }
        buf = io.StringIO()
        with patch.object(s, 'inspect_home', return_value={'verified': True, 'state': 'unlocked'}), \
                patch.object(s, 'reconcile', return_value={'started': True, 'reason': 'queued'}), \
                patch.object(s, 'checks', return_value=ready_check), \
                patch.object(s, 'userctl', return_value=completed(0, '')), \
                patch.object(s.shutil, 'which', return_value='/usr/local/bin/t3'), \
                patch.object(s, 'run', return_value=completed(0, 'Service: running\nPort: 3773\n')), \
                patch.object(s.os, 'geteuid', return_value=1000), \
                patch('sys.stdout', buf):
            result = s.resume(CFG, wait_seconds=0, as_json=True)
        self.assertTrue(result['t3_status']['present'])
        self.assertTrue(result['t3_status']['ok'])
        self.assertIn('Service: running', result['t3_status']['summary'])
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed['t3_status'], result['t3_status'])

    def test_run_cli_up_exit_codes(self):
        with patch.object(s, 'load_config', return_value=CFG), \
                patch.object(s.os, 'geteuid', return_value=1000):
            with patch.object(s, 'resume', return_value={'home': {'verified': True}, 'local_ready': True, 'state': 'degraded'}):
                self.assertEqual(s.run_cli(['up', '--user', 'dev', '--wait', '0', '--json']), 0)
            with patch.object(s, 'resume', return_value={'home': {'verified': True}, 'local_ready': False, 'state': 'degraded'}):
                self.assertEqual(s.run_cli(['up', '--user', 'dev', '--wait', '0']), 1)
            with patch.object(s, 'resume', return_value={'home': {'verified': False}, 'local_ready': False, 'state': 'locked'}):
                self.assertEqual(s.run_cli(['up', '--user', 'dev', '--wait', '0']), 2)

    def test_optional_timers_and_standalone_execution(self):
        for unit in (
            'agentic-health.timer',
            'tailnet-renew.timer',
            'dev-storage-check.timer',
            'dev-storage-audit.timer',
            'dev-storage-maintain.timer',
            'cli-proxy-api-update.timer',
            'cpa-soonest-reset.timer',
        ):
            self.assertIn(unit, s.OPTIONAL)
        self.assertEqual(s.REQUIRED, ('cli-proxy-api.service', 't3code.service'))
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'devbox/startup.py'), '--help'],
            cwd='/tmp',
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('up', proc.stdout)


if __name__ == '__main__':
    unittest.main()
