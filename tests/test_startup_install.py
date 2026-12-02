"""Unit tests for devbox.startup_install manifest-based install, rollback, and symlink safety."""
from contextlib import ExitStack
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
import devbox.startup_install as i

ASSETS_SYSTEMD = ROOT / 'assets/systemd'


def completed(code=0, out=''):
    return subprocess.CompletedProcess([], code, out, '')


class InstallerSafety(unittest.TestCase):
    def test_snapshot_roundtrip_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'file'
            p.write_bytes(b'original')
            p.chmod(0o600)
            original = i.snapshot(p)
            i.write(p, b'replacement', 0o644, os.getuid(), os.getgid())
            i.restore(p, original)
            self.assertEqual(p.read_bytes(), b'original')
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_symlink_destinations_and_parents_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            p.joinpath('real').mkdir()
            p.joinpath('alias').symlink_to(p / 'real', target_is_directory=True)
            with self.assertRaises(RuntimeError):
                i.write(p / 'alias/file', b'no')
            p.joinpath('file').symlink_to(p / 'real/target')
            with self.assertRaises(RuntimeError):
                i.snapshot(p / 'file')
            self.assertFalse((p / 'real/target').exists())

    def test_atomic_status_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / 'status.new').symlink_to(p / 'victim')
            with self.assertRaises(OSError):
                s.atomic_json(p / 'status', {'state': 'ready'})
            self.assertFalse((p / 'victim').exists())

    def test_changed_managed_file_blocks_rollback_before_service_actions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            user = root / 'dev'
            user.mkdir()
            managed = root / 'managed'
            managed.write_text('newer work')
            manifest = {
                'files': {str(managed): {'installed_sha256': i.digest(b'installed'), 'before': None}},
                'markers': {},
            }
            (user / 'install-manifest.json').write_text(json.dumps(manifest))
            with patch.object(i, 'BASE', root), patch.object(i, 'command') as cmd:
                with self.assertRaises(RuntimeError):
                    i.uninstall('dev')
                cmd.assert_not_called()
            self.assertEqual(managed.read_text(), 'newer work')


class RollbackRoundtrip(unittest.TestCase):
    def test_restores_marker_and_files_without_stopping_apps(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / 'dev'
            state.mkdir()
            original = root / 'existing'
            original.write_text('before')
            previous = i.snapshot(original)
            original.write_text('installed')
            new = root / 'added'
            new.write_text('installed-new')
            marker = root / 'auto-umount'
            marker.write_bytes(b'')
            old_marker = i.snapshot(marker)
            marker.unlink()
            manifest = {
                'files': {
                    str(original): {'before': previous, 'installed_sha256': i.digest(original.read_bytes())},
                    str(new): {'before': None, 'installed_sha256': i.digest(new.read_bytes())},
                },
                'markers': {str(marker): old_marker},
            }
            (state / 'install-manifest.json').write_text(json.dumps(manifest))
            account = NS(pw_uid=os.getuid())
            with patch.object(i, 'BASE', root), \
                    patch.object(i, 'command', return_value=completed()) as cmd, \
                    patch.object(i.pwd, 'getpwnam', return_value=account), \
                    patch.object(i.os, 'fchown'):
                i.uninstall('dev')
                calls = [' '.join(c.args) for c in cmd.call_args_list]
                self.assertFalse(any('restart' in c or 'stop t3code' in c or 'stop cli-proxy' in c for c in calls))
            self.assertEqual(original.read_text(), 'before')
            self.assertFalse(new.exists())
            self.assertTrue(marker.is_file())
            self.assertFalse((state / 'install-manifest.json').exists())


class ScopedInstaller(unittest.TestCase):
    def test_ssh_then_home_then_workspace_preserves_original_backups(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            home = root / 'home/dev'
            home.mkdir(parents=True)
            (root / 'system/etc/ssh').mkdir(parents=True)
            metadata = root / 'system/home/.ecryptfs/dev/.ecryptfs'
            metadata.mkdir(parents=True)
            (metadata / 'Private.mnt').write_text(str(home))
            (metadata / 'auto-umount').write_bytes(b'original-marker')
            (home / '.ssh').mkdir()
            (home / '.ssh/authorized_keys').write_text('restrict ssh-ed25519 fixture comment\n')
            account = NS(pw_dir=str(home), pw_uid=os.getuid() or 1000, pw_gid=os.getgid())
            runtime = NS(
                REQUIRED=('cli-proxy-api.service', 't3code.service'),
                OPTIONAL=s.OPTIONAL,
                inspect_home=lambda cfg: {'verified': True},
                mount_entries=lambda: [],
            )
            fake_spec = NS(loader=NS(exec_module=lambda module: None))
            calls = []
            fail = {'daemon': False, 'monitor_active': False, 'final_save': False}
            restart_polls = []

            def cmd(*args, check=True):
                calls.append(args)
                if args[-1] == 'daemon-reload' and fail['daemon']:
                    fail['daemon'] = False
                    raise RuntimeError('injected daemon reload failure')
                if len(args) > 2 and args[-2] == 'restart' and args[-1] == 'agentic-startup@dev.service':
                    restart_polls.append(json.loads((root / 'config/dev.json').read_text())['poll_interval'])
                output = ''
                if 'is-active' in args:
                    output = (
                        'active'
                        if args[-1] == 'ssh.service' or (fail['monitor_active'] and args[-1] == 'agentic-startup@dev.service')
                        else 'inactive'
                    )
                if 'is-enabled' in args:
                    output = 'disabled'
                if '-T' in args:
                    output = 'authorizedkeysfile /etc/ssh/authorized_keys/%u .ssh/authorized_keys\n'
                if 'prefs' in args:
                    output = '{}'
                if 'systemd-escape' in args[0]:
                    output = 'home-dev.mount'
                return subprocess.CompletedProcess(args, 0, output, '')

            def path(*args):
                value = Path(*args)
                if any(str(value) == prefix or str(value).startswith(prefix + '/') for prefix in ('/etc', '/usr/local', '/home/.ecryptfs')):
                    return root / 'system' / str(value).lstrip('/')
                return value

            for name in ('BASE', 'CONFIG', 'LIB'):
                stack.enter_context(patch.object(i, name, root / name.lower()))
            stack.enter_context(patch.object(i, 'Path', path))
            stack.enter_context(patch.object(i, 'command', side_effect=cmd))
            stack.enter_context(patch.object(i.pwd, 'getpwnam', return_value=account))
            stack.enter_context(patch.object(i.importlib.util, 'spec_from_file_location', return_value=fake_spec))
            stack.enter_context(patch.object(i.importlib.util, 'module_from_spec', return_value=runtime))
            stack.enter_context(patch.object(i.os, 'chown'))
            stack.enter_context(patch.object(i.os, 'fchown'))
            original_chmod = Path.chmod

            def chmod(p, mode, *args, **kwargs):
                return original_chmod(p, 0o755 if '/locked-homes/' in str(p) else mode, *args, **kwargs)

            stack.enter_context(patch.object(Path, 'chmod', chmod))

            options = {'components': ['ssh'], 'home_policy': 'ecryptfs'}
            i.install(ASSETS_SYSTEMD, 'dev', options)
            self.assertTrue((metadata / 'auto-umount').exists())
            self.assertFalse((home / '.config/systemd/user/agentic-workspace.target').exists())
            self.assertFalse(any('enable-linger' in call for call in calls))
            self.assertFalse(any('start' in call and call[-1] == 'agentic-startup@dev.service' for call in calls))
            key = path('/etc/ssh/authorized_keys/dev')
            self.assertEqual(key.read_text(), 'restrict ssh-ed25519 fixture comment\n')

            manifest_path = root / 'base/dev/install-manifest.json'
            original = json.loads(manifest_path.read_text())

            i.install(ASSETS_SYSTEMD, 'dev', {'components': ['home'], 'home_policy': 'ecryptfs'})
            self.assertFalse((metadata / 'auto-umount').exists())
            self.assertEqual(json.loads((root / 'config/dev.json').read_text())['components'], ['home', 'ssh'])

            before = manifest_path.read_bytes()
            fail['daemon'] = True
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                i.install(ASSETS_SYSTEMD, 'dev', {'components': ['home'], 'home_policy': 'ecryptfs'})
            self.assertFalse((metadata / 'auto-umount').exists())
            self.assertEqual(manifest_path.read_bytes(), before)

            fail['monitor_active'] = True
            save_manifest = i.save_manifest

            def fail_after_restart(p, manifest):
                if p == manifest_path and restart_polls == [40]:
                    raise RuntimeError('injected final manifest failure')
                return save_manifest(p, manifest)

            with patch.object(i, 'save_manifest', side_effect=fail_after_restart), \
                    self.assertRaisesRegex(RuntimeError, 'final manifest'):
                i.install(ASSETS_SYSTEMD, 'dev', {'components': ['home'], 'home_policy': 'ecryptfs', 'poll_interval': 40})
            self.assertEqual(restart_polls, [40, 15])
            self.assertEqual(manifest_path.read_bytes(), before)
            self.assertFalse((metadata / 'auto-umount').exists())

            fail['monitor_active'] = False
            with self.assertRaisesRegex(RuntimeError, 'application unit missing'):
                i.install(ASSETS_SYSTEMD, 'dev', {'components': ['workspace'], 'home_policy': 'ecryptfs'})
            self.assertEqual(manifest_path.read_bytes(), before)

            units = home / '.config/systemd/user'
            units.mkdir(parents=True)
            for name in (*runtime.REQUIRED, 'tailnet-renew.timer', 'tailnet-renew.service'):
                (units / name).write_text('[Service]\nExecStart=/bin/true\n')
            (home / '.local/bin').mkdir(parents=True)
            (home / '.local/bin/cli-proxy-api').write_text('fixture')
            (home / '.config/environment.d').mkdir()
            (home / '.config/environment.d/cliproxy.conf').write_text('fixture')

            i.install(ASSETS_SYSTEMD, 'dev', {'components': ['workspace'], 'home_policy': 'ecryptfs'})
            final = json.loads(manifest_path.read_text())
            for name, row in original['files'].items():
                self.assertEqual(final['files'][name]['before'], row['before'])
            self.assertEqual(final['markers'][str(metadata / 'auto-umount')]['data'], 'b3JpZ2luYWwtbWFya2Vy')
            self.assertFalse(any(call[-1] in runtime.REQUIRED and 'restart' in call for call in calls))

            self.assertTrue((root / 'lib/devbox-startup.py').is_file())
            self.assertTrue((root / 'lib/devbox-startup-install.py').is_file())
            self.assertIn('/usr/local/libexec/devbox-startup.py', path('/usr/local/bin/agentic-startup').read_text())
            self.assertIn(
                'ExecCondition=/usr/bin/python3 /usr/local/libexec/devbox-startup.py check-home --user dev',
                (units / 't3code.service.d/agentic-home.conf').read_text(),
            )
            self.assertIn(
                'ExecCondition=/usr/bin/python3 /usr/local/libexec/devbox-startup.py check-home --user dev',
                (units / 'tailnet-renew.service.d/agentic-home.conf').read_text(),
            )

    def test_standalone_execution_help_and_startup_script_flag(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'devbox/startup_install.py'), '--help'],
            cwd='/tmp',
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('--source', proc.stdout)
        self.assertIn('--startup-script', proc.stdout)
        resolved = i.resolve_startup_script(ASSETS_SYSTEMD, ROOT / 'devbox/startup.py')
        self.assertEqual(resolved, ROOT / 'devbox/startup.py')


if __name__ == '__main__':
    unittest.main()
