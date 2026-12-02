"""Unit tests for devbox.proxy, devbox.tailnet, devbox.hooks, and devbox.panel."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from devbox import config as devbox_config  # noqa: E402
from devbox import hooks, panel, proxy, tailnet  # noqa: E402


def _make_proxy_tarball(dest: Path, binary_bytes: bytes) -> str:
    with tarfile.open(dest, "w:gz") as tf:
        info = tarfile.TarInfo("cli-proxy-api")
        info.size = len(binary_bytes)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(binary_bytes))
    return hashlib.sha256(dest.read_bytes()).hexdigest()


class ProxyProvisionSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = copy.deepcopy(devbox_config.DEFAULTS)

    def test_unknown_proxy_config_preserved_without_credential_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(proxy.Path, "home", return_value=Path(tmp)):
            cfg_path = Path(tmp) / ".config/cli-proxy-api/config.yaml"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text("original: provider-config\n")
            with self.assertRaisesRegex(RuntimeError, "Existing proxy configuration"):
                proxy.configure_proxy(self.cfg)
            self.assertFalse((Path(tmp) / ".config/environment.d/cliproxy.conf").exists())
            self.assertEqual(cfg_path.read_text(), "original: provider-config\n")

    def test_configure_proxy_respects_start_services_false_and_installs_optional_timers(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(proxy.Path, "home", return_value=Path(tmp)),
            patch.object(proxy, "run") as mock_run,
        ):
            home = Path(tmp)
            agy_bin = home / ".local/bin/agy"
            agy_bin.parent.mkdir(parents=True)
            agy_bin.write_bytes(b"\x7fELFfake-agy-binary")
            agy_bin.chmod(0o755)

            cfg = copy.deepcopy(self.cfg)
            cfg["runtime"]["start_services"] = False
            cfg["runtime"]["proxy_auto_update"] = True
            cfg["runtime"]["proxy_rank_accounts"] = True
            cfg["runtime"]["agy_launcher"] = True

            proxy.configure_proxy(cfg)

            run_calls = [c.args for c in mock_run.call_args_list]
            self.assertFalse(any("start" in args or "restart" in args for args in run_calls))
            self.assertIn(("systemctl", "--user", "enable", "cli-proxy-api.service"), run_calls)
            self.assertIn(("systemctl", "--user", "enable", "cli-proxy-api-update.timer"), run_calls)
            self.assertIn(("systemctl", "--user", "enable", "cpa-soonest-reset.timer"), run_calls)
            yaml_cfg = json.loads((home / ".config/cli-proxy-api/config.yaml").read_text())
            self.assertEqual(yaml_cfg["routing"]["strategy"], "fill-first")
            self.assertTrue((home / ".local/libexec/antigravity/agy").is_file())
            self.assertIn("agy-cliproxy-launcher", agy_bin.read_text())

    def test_missing_t3_service_enforces_start_services_false(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(proxy.Path, "home", return_value=Path(tmp)),
            patch.object(proxy.shutil, "which", return_value="/usr/bin/t3"),
            patch.object(proxy, "run") as mock_run,
            patch.object(proxy.subprocess, "run") as mock_sub,
        ):
            with self.assertRaisesRegex(RuntimeError, "start_services=true"):
                proxy.configure_t3(self.cfg)
            mock_run.assert_not_called()
            mock_sub.assert_not_called()

    def test_existing_t3_service_never_restarts_and_wires_readiness_gate(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(proxy.Path, "home", return_value=Path(tmp)),
            patch.object(proxy.shutil, "which", return_value="/usr/bin/t3"),
            patch.object(proxy, "run") as mock_run,
            patch.object(proxy.subprocess, "run") as mock_sub,
        ):
            home = Path(tmp)
            unit = home / ".config/systemd/user/t3code.service"
            unit.parent.mkdir(parents=True)
            unit.write_text("existing-t3-unit")
            cfg = copy.deepcopy(self.cfg)
            cfg["runtime"]["start_services"] = True

            proxy.configure_t3(cfg)

            mock_sub.assert_not_called()
            self.assertEqual(unit.read_text(), "existing-t3-unit")
            run_calls = [c.args for c in mock_run.call_args_list]
            self.assertFalse(any("restart" in args for args in run_calls))
            self.assertIn(("systemctl", "--user", "start", "t3code.service"), run_calls)
            gate = (home / ".config/systemd/user/agentic-proxy-ready.service").read_text()
            self.assertIn("devbox proxy ready --port 8317 --wait 120", gate)
            dropin = (home / ".config/systemd/user/t3code.service.d/provision.conf").read_text()
            self.assertIn("agentic-proxy-ready.service", dropin)
            self.assertTrue((home / ".config/systemd/user/agentic-health.service").is_file())
            self.assertTrue((home / ".config/systemd/user/agentic-health.timer").is_file())

    def test_proxy_ready_allows_zero_models_and_custom_port(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models" and self.headers.get("Authorization") == "Bearer token-0":
                    body = json.dumps({"data": []}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(401)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(proxy.Path, "home", return_value=Path(tmp)):
                home = Path(tmp)
                (home / ".config/environment.d").mkdir(parents=True)
                (home / ".config/environment.d/cliproxy.conf").write_text("CLIPROXY_API_KEY=token-0\n")
                cfg = copy.deepcopy(self.cfg)
                cfg["runtime"]["proxy_port"] = server.server_port
                proxy.configure_t3_dependencies(cfg)
                gate = (home / ".config/systemd/user/agentic-proxy-ready.service").read_text()
                self.assertIn(f"devbox proxy ready --port {server.server_port} --wait 120", gate)
                self.assertTrue(proxy.proxy_ready(server.server_port))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_configure_proxy_creates_management_secret_and_handles_bcrypt_hash(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(proxy.Path, "home", return_value=Path(tmp)),
            patch.object(proxy, "run"),
        ):
            home = Path(tmp)
            cfg = copy.deepcopy(self.cfg)
            cfg["runtime"]["proxy_rank_accounts"] = True
            cfg["runtime"]["start_services"] = False
            proxy.configure_proxy(cfg)

            secret_path = home / ".config/cli-proxy-api/management-secret.txt"
            self.assertTrue(secret_path.is_file())
            self.assertEqual(secret_path.stat().st_mode & 0o777, 0o600)
            secret = secret_path.read_text().strip()
            self.assertTrue(secret)

            cfg_path = home / ".config/cli-proxy-api/config.yaml"
            doc = json.loads(cfg_path.read_text())
            self.assertEqual(doc["management"]["allow-remote"], False)
            self.assertEqual(doc["management"]["secret-key"], secret)

            # Simulate CLIProxyAPI hashing management.secret-key in place on startup.
            doc["management"]["secret-key"] = "$2a$10$abcdefghijklmnopqrstuvABCDEFGHIJKLMNOPQRSTUVWXYZ01234"
            cfg_path.write_text(json.dumps(doc, indent=2) + "\n")
            proxy.configure_proxy(cfg)
            self.assertEqual(json.loads(cfg_path.read_text())["management"]["secret-key"], doc["management"]["secret-key"])

            rc = proxy.run_cli(["rank", "--secret-file", str(home / "missing-secret.txt")])
            self.assertEqual(rc, 1)

    def test_install_proxy_preserves_auto_updated_binary_across_setup_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(proxy.Path, "home", return_value=Path(tmp)):
            home = Path(tmp)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            binary = local_bin / "cli-proxy-api"
            binary.write_bytes(b"binary")

            # Unmanaged binary without version stamp is still preserved via error.
            with self.assertRaisesRegex(RuntimeError, "Existing proxy binary preserved"):
                proxy.install_proxy(self.cfg)

            # Binary updated by our updater must not break subsequent setup --apply runs.
            (local_bin / "cli-proxy-api.agentic-version").write_text("99.0.0\n")
            (local_bin / "cli-proxy-api.agentic-updated").write_text("99.0.0\n")
            proxy.install_proxy(self.cfg)

    def test_no_credential_redirect_refuses_redirects_and_allows_valid_models(self) -> None:
        received: list[tuple[str, str | None]] = []
        state = {"mode": "redirect"}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization")))
                if state["mode"] == "ok" and self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": "claude-haiku-5-5"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leaked")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(proxy.Path, "home", return_value=Path(tmp)):
                env_dir = Path(tmp) / ".config/environment.d"
                env_dir.mkdir(parents=True)
                (env_dir / "cliproxy.conf").write_text("CLIPROXY_API_KEY=sentinel-token\n")
                self.assertFalse(proxy.proxy_ready(server.server_port))
                self.assertEqual(received, [("/v1/models", "Bearer sentinel-token")])
                state["mode"] = "ok"
                self.assertTrue(proxy.proxy_ready(server.server_port))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


class ProxyUpdaterAndRankerTests(unittest.TestCase):
    def test_rank_accounts_classifies_all_states_and_uses_cds_fallback(self) -> None:
        now = 1_800_000_000.0
        auths_payload = {
            "files": [
                {"name": "probe.json", "provider": "claude", "priority": 0, "quota": {"signals": {}}},
                {
                    "name": "overage-trap.json",
                    "provider": "claude",
                    "priority": 1,
                    "quota": {"signals": {"Anthropic-Ratelimit-Unified-7d-Reset": str(int(now + 25 * 86400))}},
                },
                {
                    "name": "active-later.json",
                    "provider": "claude",
                    "priority": 5,
                    "quota": {
                        "signals": {
                            "Anthropic-Ratelimit-Unified-7d-Reset": str(int(now + 3 * 86400)),
                            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.20",
                        }
                    },
                },
                {
                    "name": "active-soon.json",
                    "provider": "claude",
                    "priority": 1,
                    "quota": {
                        "signals": {
                            "Anthropic-Ratelimit-Unified-7d-Reset": str(int(now + 1 * 86400)),
                            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.50",
                        }
                    },
                },
                {
                    "name": "paused-5h.json",
                    "provider": "claude",
                    "priority": 2,
                    "quota": {
                        "signals": {
                            "Anthropic-Ratelimit-Unified-7d-Reset": str(int(now + 2 * 86400)),
                            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.30",
                            "Anthropic-Ratelimit-Unified-5h-Status": "rejected",
                            "Anthropic-Ratelimit-Unified-5h-Reset": str(int(now + 3600)),
                        }
                    },
                },
                {
                    "name": "exhausted-cds.json",
                    "provider": "claude",
                    "priority": 4,
                    "quota": {"signals": {}},
                },
                {"name": "disabled.json", "provider": "claude", "disabled": True, "quota": {"signals": {}}},
                {"name": "codex.json", "provider": "codex", "quota": {"signals": {}}},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth_dir = root / "auths"
            auth_dir.mkdir()
            (auth_dir / "cooldown.cds").write_text(
                json.dumps(
                    {
                        "records": [
                            {
                                "auth_id": "exhausted-cds.json",
                                "cooldown_signals": {
                                    "Anthropic-Ratelimit-Unified-7d-Reset": str(int(now + 4 * 86400)),
                                    "Anthropic-Ratelimit-Unified-7d-Utilization": "0.999",
                                    "Anthropic-Ratelimit-Unified-7d-Status": "rejected",
                                },
                            }
                        ]
                    }
                )
            )
            snapshot = root / "auth-files.json"
            snapshot.write_text(json.dumps(auths_payload))

            with patch.object(proxy.time, "time", return_value=now):
                ranked = proxy.rank_accounts(auth_dir=auth_dir, from_file=snapshot, dry_run=True)

        by_name = {row["name"]: row for row in ranked}
        self.assertNotIn("disabled.json", by_name)
        self.assertNotIn("codex.json", by_name)
        self.assertEqual(by_name["probe.json"]["class"], "probe")
        self.assertEqual(by_name["overage-trap.json"]["class"], "probe")
        self.assertEqual(by_name["active-soon.json"]["class"], "active")
        self.assertEqual(by_name["active-later.json"]["class"], "active")
        self.assertEqual(by_name["paused-5h.json"]["class"], "paused")
        self.assertEqual(by_name["exhausted-cds.json"]["class"], "exhausted")
        self.assertGreater(by_name["active-soon.json"]["priority"], by_name["active-later.json"]["priority"])
        self.assertGreater(by_name["active-later.json"]["priority"], by_name["paused-5h.json"]["priority"])
        self.assertGreater(by_name["paused-5h.json"]["priority"], by_name["exhausted-cds.json"]["priority"])

    def test_update_proxy_ua_floor_and_rollback_on_smoke_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_path = home / ".local/bin/cli-proxy-api"
            bin_path.parent.mkdir(parents=True)
            bin_path.write_text("#!/bin/sh\necho 'CLIProxyAPI Version: 8.0.31, commit: abc'\n")
            bin_path.chmod(0o755)
            cfg_path = home / ".config/cli-proxy-api/config.yaml"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text('{"port": 8317}\n')

            old_ua_tar = home / "old_ua.tar.gz"
            old_ua_script = b"#!/bin/sh\necho 'CLIProxyAPI Version: 8.0.40, commit: def'\n# claude-cli/2.1.280\n"
            old_ua_sha = _make_proxy_tarball(old_ua_tar, old_ua_script)

            good_tar = home / "good.tar.gz"
            good_script = b"#!/bin/sh\necho 'CLIProxyAPI Version: 8.0.40, commit: def'\n# claude-cli/2.1.300\n"
            good_sha = _make_proxy_tarball(good_tar, good_script)

            def fake_download_old(release, asset_name, destination):
                destination.write_bytes(old_ua_tar.read_bytes())
                self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), old_ua_sha)

            with (
                patch.object(proxy.Path, "home", return_value=home),
                patch.object(proxy, "_arch_slug", return_value="amd64"),
                patch.object(proxy, "_fetch_latest_release", return_value={"tag_name": "v8.0.40"}),
                patch.object(proxy, "_download_verified_asset", side_effect=fake_download_old),
            ):
                rc = proxy.update_proxy(now=True, min_claude_ua="2.1.290")
            self.assertEqual(rc, 1)
            self.assertIn("8.0.31", bin_path.read_text())

            real_sub_run = subprocess.run
            systemctl_calls: list[list[str]] = []

            def selective_sub_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "systemctl":
                    systemctl_calls.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0)
                return real_sub_run(cmd, *args, **kwargs)

            def fake_download_good(release, asset_name, destination):
                destination.write_bytes(good_tar.read_bytes())
                self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), good_sha)

            with (
                patch.object(proxy.Path, "home", return_value=home),
                patch.object(proxy, "_arch_slug", return_value="amd64"),
                patch.object(proxy, "_fetch_latest_release", return_value={"tag_name": "v8.0.40"}),
                patch.object(proxy, "_download_verified_asset", side_effect=fake_download_good),
                patch.object(proxy.subprocess, "run", side_effect=selective_sub_run),
                patch.object(proxy, "_smoke_healthy", side_effect=[(False, "smoke failed"), (True, "ok")]) as mock_smoke,
            ):
                rc2 = proxy.update_proxy(now=True, min_claude_ua="2.1.290")
            self.assertEqual(rc2, 1)
            self.assertEqual(mock_smoke.call_count, 2)
            self.assertEqual(len(systemctl_calls), 2)
            self.assertIn("8.0.31", bin_path.read_text())
            status_log = (home / ".local/share/cli-proxy-api/update-status.txt").read_text()
            self.assertIn("rollback to 8.0.31 ok", status_log)

    def test_wait_idle_parses_ss_traffic_bytes(self) -> None:
        ss_outputs = [
            "ESTAB 0 0 127.0.0.1:8317 127.0.0.1:50000 bytes_sent:100 bytes_received:200",
            "ESTAB 0 0 127.0.0.1:8317 127.0.0.1:50000 bytes_sent:150 bytes_received:200",
            "ESTAB 0 0 127.0.0.1:8317 127.0.0.1:50000 bytes_sent:150 bytes_received:200",
            "ESTAB 0 0 127.0.0.1:8317 127.0.0.1:50000 bytes_sent:150 bytes_received:200",
        ]
        results = [subprocess.CompletedProcess([], 0, out, "") for out in ss_outputs]
        with (
            patch.object(proxy.shutil, "which", return_value="/usr/bin/ss"),
            patch.object(proxy.subprocess, "run", side_effect=results),
            patch.object(proxy.time, "sleep"),
        ):
            self.assertTrue(proxy.wait_idle(port=8317, idle_seconds=2, max_wait=10, poll_interval=1))

    def test_agy_gateway_environment_adds_session_id_and_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env_file = home / ".config/environment.d/cliproxy.conf"
            env_file.parent.mkdir(parents=True)
            env_file.write_text("CLIPROXY_API_KEY='proxy-secret-key'\n")

            env1 = proxy.gateway_environment(home, {})
            self.assertEqual(env1["AGY_LLM_GATEWAY_URL"], "http://127.0.0.1:8317")
            self.assertEqual(env1["AGY_LLM_GATEWAY_API_KEY"], "proxy-secret-key")
            self.assertEqual(env1["AGY_LLM_GATEWAY_WIRE_PROTOCOL"], "genai")
            self.assertRegex(env1["AGY_LLM_GATEWAY_HEADERS"], r"X-Session-ID:\s*[0-9a-f-]{36}")

            env2 = proxy.gateway_environment(home, {"AGY_LLM_GATEWAY_HEADERS": "X-Session-ID: custom-id"})
            self.assertEqual(env2["AGY_LLM_GATEWAY_HEADERS"], "X-Session-ID: custom-id")


class TailnetHooksPanelTests(unittest.TestCase):
    def test_tailnet_env_generation_zero_hardcoded_orgs_and_renders_node(self) -> None:
        cfg = copy.deepcopy(devbox_config.DEFAULTS)
        cfg["network"]["account"] = "alice@example.invalid"
        cfg["network"]["login_server"] = "https://headscale.example.invalid"

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tailnet.Path, "home", return_value=Path(tmp)),
            patch.object(tailnet.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("node", "npm") else None),
            patch.object(tailnet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_sub,
            patch.object(tailnet, "run") as mock_run,
        ):
            home = Path(tmp)
            tailnet.install_oidc_renew(cfg)

            env_text = (home / ".config/devbox/tailnet.env").read_text()
            self.assertIn("TAILNET_ACCOUNT=alice@example.invalid", env_text)
            self.assertIn("TAILNET_LOGIN_SERVER=https://headscale.example.invalid", env_text)
            self.assertEqual((home / ".config/devbox/tailnet.env").stat().st_mode & 0o777, 0o600)

            svc_text = (home / ".config/systemd/user/tailnet-renew.service").read_text()
            self.assertIn("/usr/bin/node", svc_text)
            self.assertNotIn("@NODE@", svc_text)
            self.assertTrue((home / ".local/share/devbox/tailnet-oidc/renew.mjs").is_file())
            self.assertTrue((home / ".config/systemd/user/tailnet-renew.timer").is_file())
            self.assertIn("npm", mock_sub.call_args_list[0].args[0][0])
            self.assertFalse(any("start" in c.args for c in mock_run.call_args_list))

        empty_cfg = copy.deepcopy(devbox_config.DEFAULTS)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tailnet.Path, "home", return_value=Path(tmp)),
            patch.object(tailnet.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("node", "npm") else None),
            patch.object(tailnet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(tailnet, "run"),
        ):
            tailnet.install_oidc_renew(empty_cfg)
            blank_env = (Path(tmp) / ".config/devbox/tailnet.env").read_text()
            self.assertNotIn("TAILNET_ACCOUNT=", blank_env)
            self.assertNotIn("TAILNET_LOGIN_SERVER=", blank_env)

    def test_tailnet_status_and_renew_invocation(self) -> None:
        sample = {
            "BackendState": "Running",
            "Self": {
                "HostName": "devbox-test",
                "DNSName": "devbox-test.ts.net.",
                "TailscaleIPs": ["100.64.0.10"],
                "KeyExpiry": "2099-01-01T00:00:00Z",
            },
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tailnet.Path, "home", return_value=Path(tmp)),
            patch.object(tailnet.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("tailscale", "systemctl", "node", "xvfb-run") else None),
            patch.object(
                tailnet.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps(sample), ""),
                    subprocess.CompletedProcess([], 0, "ActiveState=inactive\nSubState=dead\nResult=success\nUnitFileState=enabled\n", ""),
                    subprocess.CompletedProcess([], 0, "ActiveState=active\nSubState=waiting\nResult=success\nUnitFileState=enabled\n", ""),
                ],
            ),
        ):
            info = tailnet.tailnet_status(as_json=False)
            self.assertEqual(info["backend_state"], "Running")
            self.assertGreater(info["hours_left"], 0)
            self.assertEqual(info["renew_timer"]["active"], "active")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tailnet.Path, "home", return_value=Path(tmp)),
            patch.object(tailnet.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("node", "xvfb-run") else None),
            patch.object(tailnet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_sub,
        ):
            install_dir = Path(tmp) / ".local/share/devbox/tailnet-oidc"
            install_dir.mkdir(parents=True)
            (install_dir / "renew.mjs").write_text("// stub\n")
            self.assertEqual(tailnet.renew(force=True, account="user@example.invalid"), 0)
            cmd, kwargs = mock_sub.call_args.args[0], mock_sub.call_args.kwargs
            self.assertEqual(cmd[:3], ["/usr/bin/xvfb-run", "-a", "/usr/bin/node"])
            self.assertTrue(cmd[3].endswith("renew.mjs"))
            self.assertEqual(kwargs["env"]["FORCE"], "1")
            self.assertEqual(kwargs["env"]["TAILNET_ACCOUNT"], "user@example.invalid")

    def test_hooks_idempotent_registration_preserves_existing_and_alert_dry_run(self) -> None:
        cfg = copy.deepcopy(devbox_config.DEFAULTS)
        with tempfile.TemporaryDirectory() as tmp, patch.object(hooks.Path, "home", return_value=Path(tmp)):
            hooks.configure_hooks(cfg)
            self.assertFalse((Path(tmp) / ".claude/settings.json").exists())
            self.assertFalse((Path(tmp) / ".claude/hooks/agentic-flow.py").exists())

            settings_path = Path(tmp) / ".claude/settings.json"
            settings_path.parent.mkdir(parents=True)
            settings_path.write_text(
                json.dumps(
                    {
                        "model": "sonnet",
                        "permissions": {"allow": ["Read"]},
                        "hooks": {
                            "PreToolUse": [
                                {"matcher": "Write", "hooks": [{"type": "command", "command": "/usr/local/bin/custom"}]}
                            ],
                            "PostToolUse": [{"hooks": [{"type": "command", "command": "echo done"}]}],
                        },
                    }
                )
            )
            cfg["hooks"]["claude_flow"] = True
            hooks.configure_hooks(cfg)
            hooks.configure_hooks(cfg)  # idempotent second call
            hooks.verify_hooks(cfg)

            data = json.loads(settings_path.read_text())
            self.assertEqual(data["model"], "sonnet")
            self.assertEqual(data["permissions"], {"allow": ["Read"]})
            self.assertEqual(len(data["hooks"]["PostToolUse"]), 1)
            self.assertEqual(len(data["hooks"]["PreToolUse"]), 2)
            self.assertEqual(len(data["hooks"]["Notification"]), 1)
            self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 1)
            self.assertEqual(len(data["hooks"]["SubagentStart"]), 1)

            with patch.object(hooks.subprocess, "Popen") as mock_popen:
                rc = hooks.run_cli(["alert", "question", "--session", "sess-1", "--cwd", "/tmp/work", "--dry-run"])
            self.assertEqual(rc, 0)
            mock_popen.assert_not_called()
            log_lines = (Path(tmp) / ".local/state/agentic-flow-recovery/alerts.jsonl").read_text().splitlines()
            self.assertEqual(len(log_lines), 1)
            entry = json.loads(log_lines[0])
            self.assertEqual(entry["event"], "question")
            self.assertEqual(entry["workspace"], "work")
            self.assertTrue(entry["dry_run"])

    def test_panel_configure_verify_and_status_delegation(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(panel.Path, "home", return_value=Path(tmp)),
            patch.object(panel, "_check_panel_dependencies"),
        ):
            panel.configure_panel(copy.deepcopy(devbox_config.DEFAULTS))
            panel.verify_panel(copy.deepcopy(devbox_config.DEFAULTS))
            desktop = (Path(tmp) / ".local/share/applications/rig-panel.desktop").read_text()
            self.assertIn(f"Icon={Path(tmp)}/.local/share/icons/hicolor/scalable/apps/rig-panel.svg", desktop)

            with patch.object(panel.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as mock_sub:
                rc = panel.run_cli(["status"])
            self.assertEqual(rc, 0)
            self.assertEqual(mock_sub.call_args.args[0][-1], "--status")

    def test_no_hardcoded_personal_strings_in_repo(self) -> None:
        import re

        extra_tokens = [
            tok.strip().lower()
            for tok in os.environ.get("DEVBOX_FORBIDDEN_STRINGS", "").split(",")
            if tok.strip()
        ]
        forbidden_file = ROOT / ".audit/forbidden-strings.txt"
        if forbidden_file.is_file():
            extra_tokens.extend(
                line.strip().lower()
                for line in forbidden_file.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            )

        home_re = re.compile(r"/home/(?!example\b|user\b|linuxbrew\b|dev\b)[a-z][a-z0-9._-]+")
        email_re = re.compile(r"[a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.com", re.IGNORECASE)
        for folder in ("devbox", "bin", "assets", "config", "tests"):
            base = ROOT / folder
            paths = [base] if base.is_file() else list(base.rglob("*"))
            for path in paths:
                if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                    continue
                content = path.read_text(errors="ignore")
                self.assertIsNone(home_re.search(content), f"Personal /home path found in {path.relative_to(ROOT)}")
                self.assertIsNone(email_re.search(content), f"Personal email found in {path.relative_to(ROOT)}")
                lowered = content.lower()
                for token in extra_tokens:
                    self.assertNotIn(token, lowered, f"Forbidden string {token!r} found in {path.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()
