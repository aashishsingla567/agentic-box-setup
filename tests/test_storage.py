"""Tests for devbox.storage accounting, safety invariants, and provisioning helpers."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from devbox import config as devbox_config
from devbox import storage as m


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
            assert result["roots"][0]["allocated"] == expected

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
            assert sum(result["categories"].values()) == result["roots"][0]["allocated"]
            assert result["counts"]["duplicate_hardlinks"] == 1
            assert result["roots"][0]["allocated"] < 1024**2
            assert result["roots"][0]["apparent"] > 100 * m.GIB
            assert result["counts"]["files"] == 2
            assert "project-dependencies" in result["categories"]

    def test_explicit_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ignored = home / "ignored"
            ignored.mkdir()
            (ignored / "large").write_bytes(b"x" * 100000)
            result = m.scan([home], [str(ignored)], home=home)
            assert result["counts"].get("files", 0) == 0
            assert result["skipped"][0]["reason"] == "explicit exclusion"

    def test_backing_root_must_match_inode_and_use_another_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "other"
            other.mkdir()
            with pytest.raises(ValueError, match="match"):
                m.scan([root], backing_root=other)
            with pytest.raises(ValueError, match="distinct"):
                m.scan([root], backing_root=root)

    def test_specific_prefixes_win(self):
        home = Path("/home/example")
        assert m.category(home / ".cache/pip/a", home) == "package-caches"
        assert m.category(home / ".cache/ms-playwright/a", home) == "browser-runtimes"
        assert m.category(home / ".t3/runtime/versions/a", home) == "toolchains"
        assert m.category(home / ".codex/sessions/a", home) == "agent-state"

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
            assert result["counts"]["errors"] == 1
            assert sum(result["categories"].values()) == result["roots"][0]["allocated"]

    def test_budgets_leave_available_target_and_reserved_blocks(self):
        cfg = m.defaults()
        fs = m.filesystem(m.HOME)
        allocated = sum(cfg["budgets_gib"].values()) * m.GIB
        room = fs["total"] - fs["reserved_unavailable"] - cfg["minimum_available_gib"] * m.GIB
        assert allocated <= room + m.GIB  # per-category rounding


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
            assert list(m.candidate_files(home, 30, now=time.time() + 100 * 86400)) == []

    def test_ctime_prevents_deleting_recently_created_old_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/pip"
            cache.mkdir(parents=True)
            item = cache / "item"
            item.write_text("recently extracted")
            os.utime(item, (1, 1))
            assert list(m.candidate_files(home, 30)) == []
            future = list(m.candidate_files(home, 30, now=time.time() + 100 * 86400))
            assert len(future) == 1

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
            with pytest.raises(NotADirectoryError):
                m.unlink_checked(item, before)
            assert (valuable / "item").read_text() == "keep"

    def test_changed_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = root / "cache"
            item.write_text("old")
            before = item.stat()
            item.write_text("new content")
            with pytest.raises(RuntimeError):
                m.unlink_checked(item, before)
            assert item.exists()

    def test_dry_run_preserves_and_apply_deletes_only_eligible_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/pip"
            cache.mkdir(parents=True)
            item = cache / "cache"
            item.write_bytes(b"x" * 8000)
            original_candidates = m.candidate_files
            with (
                patch.object(m, "HOME", home),
                patch.object(m, "busy_reasons", return_value=[]),
                patch.object(m, "active_cache_users", return_value=False),
                patch.object(
                    m,
                    "candidate_files",
                    side_effect=lambda h, d: original_candidates(h, d, time.time() + 100 * 86400),
                ),
            ):
                preview = m.clean({"cache_retention_days": 30})
                assert preview["removed_bytes"] == 0
                assert item.exists()
                applied = m.clean({"cache_retention_days": 30}, True)
                assert applied["removed_bytes"] > 0
                assert not item.exists()

    def test_apply_defers_during_pressure(self):
        with (
            patch.object(m, "busy_reasons", return_value=["busy"]),
            patch.object(m, "active_cache_users", return_value=False),
        ):
            result = m.clean({"cache_retention_days": 30}, True)
            assert result["files"] == 0
            assert result["skipped"] == ["busy"]

    def test_private_report_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "report.json"
            m.atomic_json(output, {"paths": ["private"]})
            assert output.stat().st_mode & 511 == 384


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

            def fake_run(argv, **_kwargs):
                calls.append(list(argv))
                # At the moment systemctl is invoked to reload/enable timers, cleanup must already be False.
                assert not json.loads(cfg_file.read_text())["cleanup_enabled"]
                return subprocess.CompletedProcess(argv, 0, "", "")

            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}),
                patch.object(m, "HOME", Path(temp)),
                patch.object(m.subprocess, "run", side_effect=fake_run),
            ):
                m.install_user_storage(cfg)

            written = json.loads(cfg_file.read_text())
            assert not written["cleanup_enabled"]
            assert written["workload"]["keep"] == "existing"
            assert written["workload"]["profile"] == "balanced"
            assert written["budgets_gib"]["build-artifacts"] == 15
            assert cfg_file.stat().st_mode & 511 == 384

            unit_dir = xdg_cfg / "systemd/user"
            for name in m.USER_UNITS:
                assert (unit_dir / name).is_file(), f"missing unit {name}"

            assert ["systemctl", "--user", "daemon-reload"] in calls
            assert ["systemctl", "--user", "enable", "--now", *m.USER_TIMERS] in calls

    def test_timers_false_disables_loaded_timers(self):
        with tempfile.TemporaryDirectory() as temp:
            xdg_cfg = Path(temp) / "config"
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            cfg["storage"]["timers"] = False
            calls = []

            def fake_run(argv, **_kwargs):
                calls.append(list(argv))
                if argv[:3] == ["systemctl", "--user", "show"]:
                    return subprocess.CompletedProcess(argv, 0, "loaded\n", "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}),
                patch.object(m, "HOME", Path(temp)),
                patch.object(m.subprocess, "run", side_effect=fake_run),
            ):
                m.install_user_storage(cfg)

            for timer in m.USER_TIMERS:
                assert ["systemctl", "--user", "disable", "--now", timer] in calls
            assert not any("enable" in c for c in calls)

    def test_symlinked_storage_config_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            xdg_cfg = Path(temp) / "config"
            cfg_dir = xdg_cfg / "dev-storage"
            cfg_dir.mkdir(parents=True)
            target = Path(temp) / "victim.json"
            target.write_text('{"cleanup_enabled": true}')
            (cfg_dir / "config.json").symlink_to(target)
            cfg = copy.deepcopy(devbox_config.DEFAULTS)

            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": temp}),
                patch.object(m, "HOME", Path(temp)),
                pytest.raises(RuntimeError),
            ):
                m.install_user_storage(cfg)
            assert target.read_text() == '{"cleanup_enabled": true}'

    def test_configure_agent_limits_requires_loaded_slice_and_applies_properties(self):
        cfg = copy.deepcopy(devbox_config.DEFAULTS)
        cfg["storage"]["agent_limits"] = {"cpu_quota_percent": 300, "cpu_weight": 75, "io_weight": 90}

        with (
            patch.object(
                m.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "not-found\n", ""),
            ),
            pytest.raises(RuntimeError, match="native agents slice"),
        ):
            m.configure_agent_limits(cfg)

        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            if argv[:3] == ["systemctl", "--user", "show"]:
                return subprocess.CompletedProcess(argv, 0, "loaded\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(m.subprocess, "run", side_effect=fake_run):
            m.configure_agent_limits(cfg)

        assert [
            "systemctl",
            "--user",
            "set-property",
            "app-t3code-agents.slice",
            "CPUQuota=300%",
            "CPUWeight=75",
            "IOWeight=90",
        ] in calls

    def test_install_system_policy_with_and_without_zswap(self):
        for use_zswap in (False, True):
            with self.subTest(memory_zswap=use_zswap):
                cfg = copy.deepcopy(devbox_config.DEFAULTS)
                cfg["storage"]["memory_zswap"] = use_zswap
                calls = []

                def fake_run(argv, calls=calls, **_kwargs):
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "", "")

                with (
                    patch.object(m.os, "geteuid", return_value=1000),
                    patch.object(m.subprocess, "run", side_effect=fake_run),
                ):
                    m.install_system_policy(cfg)

                joined = [" ".join(c) for c in calls]
                assert any("/etc/systemd/journald.conf.d/60-dev-storage.conf" in c for c in joined)
                assert any("/etc/sysctl.d/99-zz-dev-storage.conf" in c for c in joined)
                assert any("/usr/local/lib/dev-storage/dev_storage_linux.py" in c for c in joined)
                assert any("/usr/local/sbin/dev-storage-underlay" in c for c in joined)
                assert any("/etc/systemd/system/dev-storage-system-audit.service" in c for c in joined)
                assert any("/etc/systemd/system/dev-storage-system-audit.timer" in c for c in joined)
                assert any("systemctl enable --now dev-storage-system-audit.timer" in c for c in joined)
                assert any("/usr/local/sbin/dev-memory-setup" in c for c in joined) == use_zswap
                assert any("/etc/systemd/system/dev-memory-setup.service" in c for c in joined) == use_zswap
                assert any("systemctl enable --now dev-memory-setup.service" in c for c in joined) == use_zswap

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

            with (
                patch.object(m, "HOME", home),
                patch.object(m, "_state_dir", return_value=home / ".local/state/dev-storage"),
                patch.object(m, "busy_reasons", return_value=[]),
            ):
                result = m.check(cfg)

            assert any("T3 worktrees footprint" in w for w in result["warnings"])
            assert any("T3 backup footprint" in w for w in result["warnings"])
            assert wt_file.exists()
            assert bak.exists()

    def test_run_cli_subcommands_and_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            xdg_cfg = home / ".config"
            xdg_state = home / ".local/state"
            with (
                patch.dict(
                    os.environ,
                    {"HOME": temp, "XDG_CONFIG_HOME": str(xdg_cfg), "XDG_STATE_HOME": str(xdg_state)},
                ),
                patch.object(m, "HOME", home),
                patch.object(m, "busy_reasons", return_value=[]),
            ):
                assert m.run_cli(["init", "--profile", "heavy"]) == 0
                assert (xdg_cfg / "dev-storage/config.json").is_file()
                rc = m.run_cli(["status"])
                assert rc in (0, 1)
                assert (xdg_state / "dev-storage/latest-check.json").is_file()
                # Overlapping audit roots are rejected cleanly.
                assert m.run_cli(["audit", "--root", str(home), "--root", str(home / "sub")]) == 2
                # Underlay requires root.
                with patch.object(m.os, "geteuid", return_value=1000):
                    assert m.run_cli(["underlay", str(home), str(home / "out.json")]) == 2

    def test_install_user_storage_preserves_modified_user_units(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            xdg_cfg = home / ".config"
            unit_dir = xdg_cfg / "systemd/user"
            unit_dir.mkdir(parents=True)
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            cfg["storage"]["timers"] = False
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                patch.object(m, "HOME", home),
                patch.object(m, "CONFIG", xdg_cfg / "dev-storage/config.json"),
                patch.object(m, "run"),
            ):
                m.install_user_storage(cfg)
                unit = unit_dir / "dev-storage-check.service"
                assert unit.with_name(unit.name + ".agentic-sha256").is_file()
                # Local user edit to a unit must not be overwritten on rerun.
                unit.write_text("[Unit]\nDescription=custom user edit\n")
                with pytest.raises(RuntimeError, match="Existing unmanaged or modified unit preserved"):
                    m.install_user_storage(cfg)


if __name__ == "__main__":
    unittest.main()
