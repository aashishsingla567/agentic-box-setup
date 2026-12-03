"""Tests for unified `devbox` CLI router, compatibility shims, health, status, and doctor."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from devbox import cli, health, setup  # noqa: E402


class UnifiedCliTests(unittest.TestCase):
    def test_bin_devbox_help_version_and_unknown_command(self):
        help_res = subprocess.run([str(ROOT / "bin/devbox"), "--help"], text=True, capture_output=True)
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("up", help_res.stdout)
        self.assertIn("doctor", help_res.stdout)

        ver_res = subprocess.run([str(ROOT / "bin/devbox"), "--version"], text=True, capture_output=True)
        self.assertEqual(ver_res.returncode, 0)
        self.assertIn("devbox ", ver_res.stdout)

        bad_res = subprocess.run([str(ROOT / "bin/devbox"), "nonexistent-cmd"], text=True, capture_output=True)
        self.assertEqual(bad_res.returncode, 2)

    def test_compatibility_shim_argv0_routing(self):
        with tempfile.TemporaryDirectory() as temp:
            shim = Path(temp) / "dev-storage"
            shim.symlink_to(ROOT / "bin/devbox")
            res = subprocess.run([str(shim), "--help"], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("audit", res.stdout)

            sleepless_shim = Path(temp) / "sleepless"
            sleepless_shim.symlink_to(ROOT / "bin/devbox")
            res2 = subprocess.run([str(sleepless_shim), "--help"], text=True, capture_output=True)
            self.assertEqual(res2.returncode, 0)
            self.assertIn("devbox awake", res2.stdout)

    def test_install_devbox_shims_creates_symlinks_without_clobbering_regular_files(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            # An existing regular file shim must not be clobbered silently.
            (local_bin / "heavy").write_text("#!/bin/sh\necho custom\n")

            devbox_bin = setup.install_devbox_shims(home=home, include_shims=True)
            self.assertTrue(devbox_bin.is_symlink())
            self.assertEqual(devbox_bin.resolve(), (ROOT / "bin/devbox").resolve())
            self.assertTrue((local_bin / "dev-storage").is_symlink())
            self.assertFalse((local_bin / "heavy").is_symlink())
            self.assertIn("custom", (local_bin / "heavy").read_text())

    def test_health_cli_json_ready_and_degraded(self):
        with patch.object(health, "_check_proxy", return_value="authenticated proxy ready (3 models)"), \
             patch.object(health, "_check_units", return_value="proxy + T3 enabled/active"), \
             patch.object(health, "_check_t3", return_value="T3 UI HTTP 200"), \
             patch.object(health, "_check_tailnet", return_value=("Tailscale online", None)), \
             patch.object(health, "_check_power", return_value="logind lid/idle sleep disabled"):
            buf = io.StringIO()
            with patch.object(sys, "stdout", buf):
                rc = health.health_cli(["--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["state"], "ready")

        with patch.object(health, "_check_proxy", side_effect=RuntimeError("down")):
            buf = io.StringIO()
            with patch.object(sys, "stdout", buf):
                rc = health.health_cli(["--proxy-ready", "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["state"], "degraded")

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
            "storage": {"warnings": ["stale audit"], "resources": {}, "filesystems": [], "timeshift": {}, "cleanup_enabled": False},
        }
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        buf = io.StringIO()
        with patch.object(health, "collect_status", return_value=fake_summary), \
             patch.object(health.shutil, "which", return_value="/usr/bin/t3"), \
             patch.object(health.subprocess, "run", side_effect=fake_run), \
             patch.object(sys, "stdout", buf):
            rc = health.doctor_cli(["--fix", "--t3", "--json"])

        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertTrue(any("tailnet-renew.service" in a for a in out["actions"]))
        self.assertFalse(any("custom-unsafe.service" in a for a in out["actions"]))
        self.assertIn(["t3", "doctor"], calls)

    def test_cli_routes_to_all_subsystems(self):
        with patch.object(cli.setup, "run_cli", return_value=0) as mock_setup:
            self.assertEqual(cli.main(["setup", "--list"]), 0)
            mock_setup.assert_called_once_with(["--list"])
        with patch.object(cli.startup, "run_cli", return_value=0) as mock_startup:
            self.assertEqual(cli.main(["up", "--json"]), 0)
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
            self.assertEqual(health._failed_user_units(), ["tailnet-renew.service"])

        buf = io.StringIO()
        ts_out = json.dumps({"BackendState": "Running", "Self": {"Online": True, "KeyExpiry": "2099-01-01T00:00:00Z"}})
        with patch.object(sys, "stdout", buf), \
             patch.object(health, "_check_proxy", return_value="ok"), \
             patch.object(health, "_check_units", return_value="ok"), \
             patch.object(health, "_check_t3", return_value="ok"), \
             patch.object(health, "_check_power", return_value="ok"), \
             patch.object(health, "_failed_user_units", return_value=[]), \
             patch.object(health, "_timer_states", return_value={}), \
             patch.object(health, "_t3_status_text", return_value="Service installed"), \
             patch.object(health.storage, "check", return_value={"warnings": [], "resources": {}, "filesystems": [], "timeshift": {}, "cleanup_enabled": False}), \
             patch.object(health.tailnet.shutil, "which", return_value="/usr/bin/tailscale"), \
             patch.object(health.tailnet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ts_out, "")):
            summary = health.collect_status()
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(summary["checks"]["tailnet"]["state"], "ok")
        self.assertEqual(summary["overall"], "ready")

    def test_panel_shim_not_created_and_stale_symlink_healed(self):
        from devbox import panel

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            devbox_bin = local_bin / "devbox"
            devbox_bin.symlink_to(ROOT / "bin/devbox")
            # Simulate stale rig-panel -> devbox symlink from earlier versions.
            (local_bin / "rig-panel").symlink_to(devbox_bin)

            setup.install_devbox_shims(home=home, include_shims=True)
            self.assertFalse((local_bin / "rig-panel").exists())

            with patch.object(panel.Path, "home", return_value=home), \
                 patch.object(panel, "_check_panel_dependencies"):
                panel.configure_panel({})
                self.assertTrue((local_bin / "rig-panel").is_file())
                self.assertFalse((local_bin / "rig-panel").is_symlink())
                # Even if a symlink somehow exists, _panel_executables must not feed bin/devbox to bash.
                (local_bin / "rig-panel").unlink()
                (local_bin / "rig-panel").symlink_to(devbox_bin)
                bin_path, _ = panel._panel_executables(home)
                self.assertEqual(bin_path, ROOT / "assets/rig_panel/bin/rig-panel")

            # Unmanaged devbox symlink (e.g., Jetify devbox) must never be clobbered.
            other_bin = Path(temp) / "other-devbox"
            other_bin.write_text("#!/bin/sh\n")
            devbox_bin.unlink()
            devbox_bin.symlink_to(other_bin)
            with self.assertRaisesRegex(RuntimeError, "unmanaged symlink"):
                setup.install_devbox_shims(home=home, include_shims=False)

    def test_health_power_defaults_custom_ports_and_bad_storage_json(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / ".config/cli-proxy-api").mkdir(parents=True)
            (home / ".config/cli-proxy-api/config.yaml").write_text(json.dumps({"port": 9317}))
            (home / ".config/systemd/user/t3code.service.d").mkdir(parents=True)
            (home / ".config/systemd/user/t3code.service.d/provision.conf").write_text("[Service]\nEnvironment=T3CODE_PORT=4773\n")
            (home / ".config/dev-storage").mkdir(parents=True)
            (home / ".config/dev-storage/config.json").write_text("{malformed json")

            self.assertEqual(health._configured_proxy_port(home), 9317)
            self.assertEqual(health._configured_t3_port(home), 4773)

            with patch.object(health.run_mod, "SLEEPLESS_CONF_DEST", home / "nonexistent-sleepless.conf"):
                self.assertIn("sleepless off", health._check_power())

            with patch.object(health.Path, "home", return_value=home), \
                 patch.object(health.storage, "CONFIG", home / ".config/dev-storage/config.json"), \
                 patch.object(health, "_check_proxy", return_value="ok"), \
                 patch.object(health, "_check_units", return_value="ok"), \
                 patch.object(health, "_check_t3", return_value="ok"), \
                 patch.object(health, "_check_power", return_value="system power defaults (sleepless off)"), \
                 patch.object(health, "_failed_user_units", return_value=[]), \
                 patch.object(health, "_timer_states", return_value={}), \
                 patch.object(health, "_t3_status_text", return_value=None), \
                 patch.object(health.tailnet, "tailnet_status", return_value={"online": True, "backend_state": "Running"}):
                summary = health.collect_status()
            self.assertEqual(summary["overall"], "ready")
            self.assertTrue(summary["storage"]["warnings"])


if __name__ == "__main__":
    unittest.main()
