"""Tests for unified `devbox` CLI router, compatibility shims, health, status, and doctor."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from devbox import cli, health, setup

ROOT = Path(__file__).resolve().parents[1]


class UnifiedCliTests(unittest.TestCase):
    def test_bin_devbox_help_version_and_unknown_command(self):
        help_res = subprocess.run([str(ROOT / "bin/devbox"), "--help"], text=True, capture_output=True)
        assert help_res.returncode == 0
        assert "up" in help_res.stdout
        assert "doctor" in help_res.stdout

        ver_res = subprocess.run([str(ROOT / "bin/devbox"), "--version"], text=True, capture_output=True)
        assert ver_res.returncode == 0
        assert "devbox " in ver_res.stdout

        bad_res = subprocess.run([str(ROOT / "bin/devbox"), "nonexistent-cmd"], text=True, capture_output=True)
        assert bad_res.returncode == 2

    def test_compatibility_shim_argv0_routing(self):
        with tempfile.TemporaryDirectory() as temp:
            shim = Path(temp) / "dev-storage"
            shim.symlink_to(ROOT / "bin/devbox")
            res = subprocess.run([str(shim), "--help"], text=True, capture_output=True)
            assert res.returncode == 0
            assert "audit" in res.stdout

            sleepless_shim = Path(temp) / "sleepless"
            sleepless_shim.symlink_to(ROOT / "bin/devbox")
            res2 = subprocess.run([str(sleepless_shim), "--help"], text=True, capture_output=True)
            assert res2.returncode == 0
            assert "devbox awake" in res2.stdout

    def test_install_devbox_shims_creates_symlinks_without_clobbering_regular_files(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            # An existing regular file shim must not be clobbered silently.
            (local_bin / "heavy").write_text("#!/bin/sh\necho custom\n")

            devbox_bin = setup.install_devbox_shims(home=home, include_shims=True)
            assert devbox_bin.is_symlink()
            assert devbox_bin.resolve() == (ROOT / "bin/devbox").resolve()
            assert (local_bin / "dev-storage").is_symlink()
            assert (local_bin / "claude-cloud").resolve() == (ROOT / "bin/claude-cloud").resolve()
            assert not (local_bin / "heavy").is_symlink()
            assert "custom" in (local_bin / "heavy").read_text()

    def test_health_cli_json_ready_and_degraded(self):
        with (
            patch.object(health, "_check_proxy", return_value="authenticated proxy ready (3 models)"),
            patch.object(health, "_check_units", return_value="proxy + T3 enabled/active"),
            patch.object(health, "_check_t3", return_value="T3 UI HTTP 200"),
            patch.object(health, "_check_tailnet", return_value=("Tailscale online", None)),
            patch.object(health, "_check_power", return_value="logind lid/idle sleep disabled"),
        ):
            buf = io.StringIO()
            with patch.object(sys, "stdout", buf):
                rc = health.health_cli(["--json"])
            assert rc == 0
            payload = json.loads(buf.getvalue())
            assert payload["state"] == "ready"

        with patch.object(health, "_check_proxy", side_effect=RuntimeError("down")):
            buf = io.StringIO()
            with patch.object(sys, "stdout", buf):
                rc = health.health_cli(["--proxy-ready", "--json"])
            assert rc == 1
            assert json.loads(buf.getvalue())["state"] == "degraded"

    def test_doctor_fix_recovers_safe_failed_units_and_delegates_t3(self):
        fake_summary = {
            "overall": "degraded",
            "checks": {
                "proxy": {"state": "ok", "detail": "ok"},
                "services": {"state": "ok", "detail": "ok"},
                "t3": {"state": "fail", "detail": "down"},
                "tailnet": {"state": "ok", "detail": "Running", "warning": "key expires in 10.0h"},
                "power": {"state": "ok", "detail": "ok"},
            },
            "t3_status": "Service installed",
            "zswap_enabled": False,
            "failed_user_units": ["tailnet-renew.service", "custom-unsafe.service"],
            "timers": {},
            "storage": {
                "warnings": ["stale audit"],
                "resources": {},
                "filesystems": [],
                "cleanup_enabled": False,
            },
        }
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        buf = io.StringIO()
        with (
            patch.object(health, "collect_status", return_value=fake_summary),
            patch.object(health, "_doctor_extra_checks", return_value=[]),
            patch.object(health.shutil, "which", return_value="/usr/bin/t3"),
            patch.object(health.subprocess, "run", side_effect=fake_run),
            patch.object(sys, "stdout", buf),
        ):
            rc = health.doctor_cli(["--fix", "--t3", "--json"])

        assert rc == 1
        out = json.loads(buf.getvalue())
        assert any("tailnet-renew.service" in a for a in out["actions"])
        assert not any("custom-unsafe.service" in a for a in out["actions"])
        assert ["t3", "doctor"] in calls

    def test_cli_routes_to_all_subsystems(self):
        with patch.object(cli.setup, "run_cli", return_value=0) as mock_setup:
            assert cli.main(["setup", "--list"]) == 0
            mock_setup.assert_called_once_with(["--list"])
        with patch.object(cli.startup, "run_cli", return_value=0) as mock_startup:
            assert cli.main(["up", "--json"]) == 0
            mock_startup.assert_called_once_with(["up", "--json"])

    def test_failed_user_units_filters_only_managed_devbox_services_and_collect_status_is_silent(self):
        sample_failed = (
            "t3code-claude-29f6006c.scope loaded failed failed T3 Claude\n"
            "pulseaudio.service loaded failed failed Sound Service\n"
            "tailnet-renew.service loaded failed failed Renew Headscale\n"
        )
        with patch.object(
            health.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, sample_failed, ""),
        ):
            assert health._failed_user_units() == ["tailnet-renew.service"]

        buf = io.StringIO()
        ts_out = json.dumps({"BackendState": "Running", "Self": {"Online": True, "KeyExpiry": "2099-01-01T00:00:00Z"}})
        with (
            patch.object(sys, "stdout", buf),
            patch.object(health, "_check_proxy", return_value="ok"),
            patch.object(health, "_check_units", return_value="ok"),
            patch.object(health, "_check_t3", return_value="ok"),
            patch.object(health, "_check_power", return_value="ok"),
            patch.object(health, "_failed_user_units", return_value=[]),
            patch.object(health, "_timer_states", return_value={}),
            patch.object(health, "_t3_status_text", return_value="Service installed"),
            patch.object(
                health.storage,
                "check",
                return_value={
                    "warnings": [],
                    "resources": {},
                    "filesystems": [],
                    "cleanup_enabled": False,
                },
            ),
            patch.object(health.tailnet.shutil, "which", return_value="/usr/bin/tailscale"),
            patch.object(health.tailnet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ts_out, "")),
        ):
            summary = health.collect_status()
        assert buf.getvalue() == ""
        assert summary["checks"]["tailnet"]["state"] == "ok"
        assert summary["overall"] == "ready"

    def test_install_devbox_shims_refuses_a_foreign_devbox_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            foreign = home / "other-devbox"
            foreign.write_text("#!/bin/sh\n")
            (local_bin / "devbox").symlink_to(foreign)
            with pytest.raises(RuntimeError, match="unmanaged symlink"):
                setup.install_devbox_shims(home=home, include_shims=False)

    def test_health_power_defaults_custom_ports_and_bad_storage_json(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / ".config/cli-proxy-api").mkdir(parents=True)
            (home / ".config/cli-proxy-api/config.yaml").write_text(json.dumps({"port": 9317}))
            (home / ".config/systemd/user/t3code.service.d").mkdir(parents=True)
            (home / ".config/systemd/user/t3code.service.d/provision.conf").write_text(
                "[Service]\nEnvironment=T3CODE_PORT=4773\n"
            )
            (home / ".config/dev-storage").mkdir(parents=True)
            (home / ".config/dev-storage/config.json").write_text("{malformed json")

            assert health._configured_proxy_port(home) == 9317
            assert health._configured_t3_port(home) == 4773

            with patch.object(health.run_mod, "SLEEPLESS_CONF_DEST", home / "nonexistent-sleepless.conf"):
                assert "normal sleep settings" in health._check_power()

            with (
                patch.object(health.Path, "home", return_value=home),
                patch.object(health.storage, "CONFIG", home / ".config/dev-storage/config.json"),
                patch.object(health, "_check_proxy", return_value="ok"),
                patch.object(health, "_check_units", return_value="ok"),
                patch.object(health, "_check_t3", return_value="ok"),
                patch.object(health, "_check_power", return_value="uses the normal sleep settings"),
                patch.object(health, "_failed_user_units", return_value=[]),
                patch.object(health, "_timer_states", return_value={}),
                patch.object(health, "_t3_status_text", return_value=None),
                patch.object(health.tailnet, "tailnet_status", return_value={"online": True, "hours_remaining": None}),
            ):
                summary = health.collect_status()
            assert summary["overall"] == "ready"
            assert summary["storage"]["warnings"]

    def test_doctor_extra_check_helpers(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            pack_dir = home / "t3code/.git/objects/pack"
            pack_dir.mkdir(parents=True)
            pack = pack_dir / "tmp_pack_deadbeef"
            pack.write_bytes(b"x" * 64)
            rows = health._check_git_tmp_packs(home, warn_bytes=32)
            assert len(rows) == 1
            assert rows[0][0] == "warn"
            assert "tmp_pack_deadbeef" in rows[0][2]

        with patch.object(
            health.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "Memory cgroup out of memory: Killed process 123\n", ""),
        ):
            oom_rows = health._check_recent_oom_kills()
            assert len(oom_rows) == 1
            assert "2 OOM kill(s)" in oom_rows[0][2]

        with patch.object(
            health.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "uv delta ", ""),
        ):
            path_rows = health._check_clean_shell_path(Path(temp))
            assert len(path_rows) == 1
            assert "uv, delta" in path_rows[0][2]


if __name__ == "__main__":
    unittest.main()
