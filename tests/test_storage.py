"""Tests for devbox.storage accounting, safety invariants, and provisioning helpers."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from devbox import config as devbox_config  # noqa: E402
from devbox import storage as m  # noqa: E402


class AccountingTests(unittest.TestCase):
    def test_allocated_total_matches_gnu_du(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for i in range(10):
                p = home / str(i) / "node_modules"
                p.mkdir(parents=True)
                (p / "file").write_bytes(b"x" * (i * 1234))
            os.link(home / "3/node_modules/file", home / "link")
            expected = int(subprocess.check_output(["du", "-sx", "-B1", str(home)], text=True).split()[0])
            result = m.scan([home], home=home)
            self.assertEqual(result["roots"][0]["allocated"], expected)

    def test_exclusive_totals_hardlinks_sparse_files_and_symlinks(self):
        # eCryptfs zero-fills sparse truncates; use /tmp when available so 128 GiB stays sparse.
        temp_parent = "/tmp" if Path("/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(dir=temp_parent) as tmp:
            home = Path(tmp)
            dep = home / "Development/app/node_modules/pkg"
            dep.mkdir(parents=True)
            original = dep / "file\nwith-tab\tname"
            original.write_bytes(b"x" * 9000)
            os.link(original, dep / "hardlink")
            (home / "external").symlink_to("/usr", target_is_directory=True)
            sparse = home / "sparse.img"
            with sparse.open("wb") as stream:
                stream.truncate(128 * m.GIB)
            result = m.scan([home], home=home)
            self.assertEqual(sum(result["categories"].values()), result["roots"][0]["allocated"])
            self.assertEqual(result["counts"]["duplicate_hardlinks"], 1)
            self.assertLess(result["roots"][0]["allocated"], 1024 ** 2)
            self.assertGreater(result["roots"][0]["apparent"], 100 * m.GIB)
            self.assertEqual(result["counts"]["files"], 2)
            self.assertIn("project-dependencies", result["categories"])

    def test_explicit_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ignored = home / "ignored"
            ignored.mkdir()
            (ignored / "large").write_bytes(b"x" * 100000)
            result = m.scan([home], [str(ignored)], home=home)
            self.assertEqual(result["counts"].get("files", 0), 0)
            self.assertEqual(result["skipped"][0]["reason"], "explicit exclusion")

    def test_backing_root_must_match_inode_and_use_another_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "other"
            other.mkdir()
            with self.assertRaisesRegex(ValueError, "match"):
                m.scan([root], backing_root=other)
            with self.assertRaisesRegex(ValueError, "distinct"):
                m.scan([root], backing_root=root)

    def test_specific_prefixes_win(self):
        home = Path("/home/example")
        self.assertEqual(m.category(home / ".cache/pip/a", home), "package-caches")
        self.assertEqual(m.category(home / ".cache/ms-playwright/a", home), "browser-runtimes")
        self.assertEqual(m.category(home / ".t3/runtime/versions/a", home), "toolchains")
        self.assertEqual(m.category(home / ".codex/sessions/a", home), "agent-state")

    def test_unreadable_directory_retains_its_own_blocks_and_reports_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            blocked = home / "blocked"
            blocked.mkdir()
            original_scandir = os.scandir

            def scandir(path):
                if Path(path) == blocked:
                    raise PermissionError("test: permission denied")
                return original_scandir(path)

            with patch.object(m.os, "scandir", side_effect=scandir):
                result = m.scan([home], home=home)
            self.assertEqual(result["counts"]["errors"], 1)
            self.assertEqual(sum(result["categories"].values()), result["roots"][0]["allocated"])

    def test_budgets_leave_available_target_and_reserved_blocks(self):
        cfg = m.defaults()
        fs = m.filesystem(m.HOME)
        allocated = sum(cfg["budgets_gib"].values()) * m.GIB
        room = fs["total"] - fs["reserved_unavailable"] - cfg["minimum_available_gib"] * m.GIB
        self.assertLessEqual(allocated, room + m.GIB)  # per-category rounding


class CleanupTests(unittest.TestCase):
    def test_symlinked_cache_and_hardlinks_are_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            outside = home / "valuable"
            outside.mkdir()
            (outside / "keep").write_text("keep")
            (home / ".cache").mkdir()
            (home / ".cache/pip").symlink_to(outside, target_is_directory=True)
            npm = home / ".npm/_cacache"
            npm.mkdir(parents=True)
            (npm / "shared").write_text("keep")
            os.link(npm / "shared", home / "shared")
            self.assertEqual(list(m.candidate_files(home, 30, now=time.time() + 100 * 86400)), [])

    def test_ctime_prevents_deleting_recently_created_old_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/pip"
            cache.mkdir(parents=True)
            item = cache / "item"
            item.write_text("recently extracted")
            os.utime(item, (1, 1))
            self.assertEqual(list(m.candidate_files(home, 30)), [])
            future = list(m.candidate_files(home, 30, now=time.time() + 100 * 86400))
            self.assertEqual(len(future), 1)

    def test_replaced_directory_symlink_cannot_escape_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / "cache"
            cache.mkdir()
            item = cache / "item"
            item.write_text("cache")
            before = item.stat()
            cache.rename(home / "old-cache")
            valuable = home / "valuable"
            valuable.mkdir()
            (valuable / "item").write_text("keep")
            cache.symlink_to(valuable, target_is_directory=True)
            with self.assertRaises(OSError):
                m.unlink_checked(cache, item, before)
            self.assertEqual((valuable / "item").read_text(), "keep")

    def test_changed_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = root / "cache"
            item.write_text("old")
            before = item.stat()
            item.write_text("new content")
            with self.assertRaises(RuntimeError):
                m.unlink_checked(root, item, before)
            self.assertTrue(item.exists())

    def test_dry_run_preserves_and_apply_deletes_only_eligible_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/pip"
            cache.mkdir(parents=True)
            item = cache / "cache"
            item.write_bytes(b"x" * 8000)
            original_candidates = m.candidate_files
            with patch.object(m, "HOME", home), patch.object(m, "busy_reasons", return_value=[]), \
                 patch.object(m, "active_cache_users", return_value=False), \
                 patch.object(
                     m,
                     "candidate_files",
                     side_effect=lambda h, d: original_candidates(h, d, time.time() + 100 * 86400),
                 ):
                preview = m.clean({"cache_retention_days": 30})
                self.assertEqual(preview["removed_bytes"], 0)
                self.assertTrue(item.exists())
                applied = m.clean({"cache_retention_days": 30}, True)
                self.assertGreater(applied["removed_bytes"], 0)
                self.assertFalse(item.exists())

    def test_apply_defers_during_pressure(self):
        with patch.object(m, "busy_reasons", return_value=["busy"]), \
             patch.object(m, "active_cache_users", return_value=False):
            result = m.clean({"cache_retention_days": 30}, True)
            self.assertEqual(result["files"], 0)
            self.assertEqual(result["skipped"], ["busy"])

    def test_private_report_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "report.json"
            m.atomic_json(output, {"paths": ["private"]})
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)


class StorageProvisioningTests(unittest.TestCase):
    def test_cleanup_off_precedes_enabling_overdue_timers(self):
        with tempfile.TemporaryDirectory() as temp:
            xdg_cfg = Path(temp) / "config"
            cfg_file = xdg_cfg / "dev-storage/config.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(
                json.dumps({"cleanup_enabled": True, "budgets_gib": {}, "workload": {"keep": "existing"}})
            )
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            cfg["storage"]["cleanup"] = False
            cfg["storage"]["timers"] = True
            cfg["storage"]["budgets_gib"] = {"build-artifacts": 15}
            calls = []

            def fake_run(argv, **kwargs):
                calls.append(list(argv))
                # At the moment systemctl is invoked to reload/enable timers, cleanup must already be False.
                self.assertFalse(json.loads(cfg_file.read_text())["cleanup_enabled"])
                return subprocess.CompletedProcess(argv, 0, "", "")

            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}), \
                 patch.object(m, "HOME", Path(temp)), \
                 patch.object(m.subprocess, "run", side_effect=fake_run):
                m.install_user_storage(cfg)

            written = json.loads(cfg_file.read_text())
            self.assertFalse(written["cleanup_enabled"])
            self.assertEqual(written["workload"]["keep"], "existing")
            self.assertEqual(written["workload"]["profile"], "balanced")
            self.assertEqual(written["budgets_gib"]["build-artifacts"], 15)
            self.assertEqual(cfg_file.stat().st_mode & 0o777, 0o600)

            unit_dir = xdg_cfg / "systemd/user"
            for name in m.USER_UNITS:
                self.assertTrue((unit_dir / name).is_file(), f"missing unit {name}")

            self.assertIn(["systemctl", "--user", "daemon-reload"], calls)
            self.assertIn(
                ["systemctl", "--user", "enable", "--now", *m.USER_TIMERS],
                calls,
            )

    def test_timers_false_disables_loaded_timers(self):
        with tempfile.TemporaryDirectory() as temp:
            xdg_cfg = Path(temp) / "config"
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            cfg["storage"]["timers"] = False
            calls = []

            def fake_run(argv, **kwargs):
                calls.append(list(argv))
                if argv[:3] == ["systemctl", "--user", "show"]:
                    return subprocess.CompletedProcess(argv, 0, "loaded\n", "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}), \
                 patch.object(m, "HOME", Path(temp)), \
                 patch.object(m.subprocess, "run", side_effect=fake_run):
                m.install_user_storage(cfg)

            for timer in m.USER_TIMERS:
                self.assertIn(["systemctl", "--user", "disable", "--now", timer], calls)
            self.assertFalse(any("enable" in c for c in calls))

    def test_symlinked_storage_config_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            xdg_cfg = Path(temp) / "config"
            cfg_dir = xdg_cfg / "dev-storage"
            cfg_dir.mkdir(parents=True)
            target = Path(temp) / "victim.json"
            target.write_text('{"cleanup_enabled": true}')
            (cfg_dir / "config.json").symlink_to(target)
            cfg = copy.deepcopy(devbox_config.DEFAULTS)

            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}), \
                 patch.object(m, "HOME", Path(temp)), \
                 self.assertRaises(RuntimeError):
                m.install_user_storage(cfg)
            self.assertEqual(target.read_text(), '{"cleanup_enabled": true}')

    def test_configure_agent_limits_requires_loaded_slice_and_applies_properties(self):
        cfg = copy.deepcopy(devbox_config.DEFAULTS)
        cfg["storage"]["agent_limits"] = {"cpu_quota_percent": 300, "cpu_weight": 75, "io_weight": 90}

        with patch.object(
            m.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "not-found\n", ""),
        ):
            with self.assertRaisesRegex(RuntimeError, "native agents slice"):
                m.configure_agent_limits(cfg)

        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[:3] == ["systemctl", "--user", "show"]:
                return subprocess.CompletedProcess(argv, 0, "loaded\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(m.subprocess, "run", side_effect=fake_run):
            m.configure_agent_limits(cfg)

        self.assertIn(
            [
                "systemctl",
                "--user",
                "set-property",
                "app-t3code-agents.slice",
                "CPUQuota=300%",
                "CPUWeight=75",
                "IOWeight=90",
            ],
            calls,
        )

    def test_install_system_policy_with_and_without_zswap(self):
        for use_zswap in (False, True):
            with self.subTest(memory_zswap=use_zswap):
                cfg = copy.deepcopy(devbox_config.DEFAULTS)
                cfg["storage"]["memory_zswap"] = use_zswap
                calls = []

                def fake_run(argv, **kwargs):
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "", "")

                with patch.object(m.os, "geteuid", return_value=1000), \
                     patch.object(m.subprocess, "run", side_effect=fake_run):
                    m.install_system_policy(cfg)

                joined = [" ".join(c) for c in calls]
                self.assertTrue(any("/etc/systemd/journald.conf.d/60-dev-storage.conf" in c for c in joined))
                self.assertTrue(any("/etc/sysctl.d/99-zz-dev-storage.conf" in c for c in joined))
                self.assertTrue(any("/usr/local/lib/dev-storage/dev_storage_linux.py" in c for c in joined))
                self.assertTrue(any("/usr/local/sbin/dev-storage-underlay" in c for c in joined))
                self.assertTrue(any("/etc/systemd/system/dev-storage-system-audit.service" in c for c in joined))
                self.assertTrue(any("/etc/systemd/system/dev-storage-system-audit.timer" in c for c in joined))
                self.assertTrue(any("systemctl enable --now dev-storage-system-audit.timer" in c for c in joined))
                self.assertEqual(
                    any("/usr/local/sbin/dev-memory-setup" in c for c in joined),
                    use_zswap,
                )
                self.assertEqual(
                    any("/etc/systemd/system/dev-memory-setup.service" in c for c in joined),
                    use_zswap,
                )
                self.assertEqual(
                    any("systemctl enable --now dev-memory-setup.service" in c for c in joined),
                    use_zswap,
                )

    def test_t3_worktree_and_backup_footprint_warnings_do_not_delete(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            wt = home / ".t3/worktrees/proj"
            wt.mkdir(parents=True)
            wt_file = wt / "blob.bin"
            wt_file.write_bytes(b"a" * 65536)

            userdata = home / ".t3/userdata"
            userdata.mkdir(parents=True)
            bak = userdata / "statev2.sqlite.pre-0.1.11.bak"
            bak.write_bytes(b"b" * 65536)

            cfg = m.defaults()
            cfg["t3_worktree_warning_gib"] = 0.00001
            cfg["t3_backup_warning_gib"] = 0.00001

            with patch.object(m, "HOME", home), \
                 patch.object(m, "_state_dir", return_value=home / ".local/state/dev-storage"), \
                 patch.object(m, "busy_reasons", return_value=[]):
                result = m.check(cfg)

            self.assertTrue(any("T3 worktrees footprint" in w for w in result["warnings"]))
            self.assertTrue(any("T3 backup footprint" in w for w in result["warnings"]))
            self.assertTrue(wt_file.exists())
            self.assertTrue(bak.exists())

    def test_run_cli_subcommands_and_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            xdg_cfg = home / ".config"
            xdg_state = home / ".local/state"
            with patch.dict(
                os.environ,
                {"HOME": temp, "XDG_CONFIG_HOME": str(xdg_cfg), "XDG_STATE_HOME": str(xdg_state)},
            ), patch.object(m, "HOME", home), patch.object(m, "busy_reasons", return_value=[]):
                self.assertEqual(m.run_cli(["init", "--profile", "heavy"]), 0)
                self.assertTrue((xdg_cfg / "dev-storage/config.json").is_file())
                rc = m.run_cli(["status"])
                self.assertIn(rc, (0, 1))
                self.assertTrue((xdg_state / "dev-storage/latest-check.json").is_file())
                # Overlapping audit roots are rejected cleanly.
                self.assertEqual(m.run_cli(["audit", "--root", str(home), "--root", str(home / "sub")]), 2)
                # Underlay requires root.
                with patch.object(m.os, "geteuid", return_value=1000):
                    self.assertEqual(m.run_cli(["underlay", str(home), str(home / "out.json")]), 2)

    def test_install_user_storage_preserves_modified_user_units(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            xdg_cfg = home / ".config"
            unit_dir = xdg_cfg / "systemd/user"
            unit_dir.mkdir(parents=True)
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            cfg["storage"]["timers"] = False
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}), \
                 patch.object(m, "HOME", home), \
                 patch.object(m, "CONFIG", xdg_cfg / "dev-storage/config.json"), \
                 patch.object(m, "run"):
                m.install_user_storage(cfg)
                unit = unit_dir / "dev-storage-check.service"
                self.assertTrue((unit.with_name(unit.name + ".agentic-sha256")).is_file())
                # Local user edit to a unit must not be overwritten on rerun.
                unit.write_text("[Unit]\nDescription=custom user edit\n")
                with self.assertRaisesRegex(RuntimeError, "Existing unmanaged or modified unit preserved"):
                    m.install_user_storage(cfg)


if __name__ == "__main__":
    unittest.main()
