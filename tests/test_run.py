"""Tests for devbox.run (heavy, build, agent) and devbox awake / sleepless."""

from __future__ import annotations

import copy
import fcntl
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from devbox import config as devbox_config
from devbox import run as m

ROOT = Path(__file__).resolve().parents[1]


class RunValidationTests(unittest.TestCase):
    def test_run_cli_requires_subcommand_and_command(self):
        for argv in (
            [],
            ["unknown", "true"],
            ["heavy"],
            ["heavy", "--light"],
            ["heavy", "--"],
            ["build"],
            ["build", "--"],
            ["agent"],
            ["agent", "--"],
        ):
            with self.subTest(argv=argv), pytest.raises(SystemExit) as ctx:
                m.run_cli(argv)
            assert ctx.value.code == 2

    def test_build_and_agent_reject_missing_binary(self):
        with patch.object(m.shutil, "which", return_value=None):
            for kind in ("build", "agent"):
                with self.subTest(kind=kind), pytest.raises(SystemExit) as ctx:
                    m.run_cli([kind, "no-such-binary-xyz"])
                assert ctx.value.code == 2

    def test_awake_cli_rejects_invalid_option_combinations(self):
        for argv in (["--on", "extra"], ["--off", "extra"], ["--"]):
            with self.subTest(argv=argv), pytest.raises(SystemExit) as ctx:
                m.awake_cli(argv)
            assert ctx.value.code == 2


class HeavyTests(unittest.TestCase):
    def test_heavy_light_invokes_bounded_systemd_scope(self):
        with patch.dict(os.environ, {}, clear=False), patch.object(m.os, "execvp") as execvp:
            m.run_cli(["heavy", "--light", "--", "ls", "-la"])
        execvp.assert_called_once_with(
            "systemd-run",
            [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                "-p",
                "MemoryMax=1536M",
                "-p",
                "CPUQuota=100%",
                "-p",
                "TasksMax=96",
                "nice",
                "-n",
                "15",
                "ls",
                "-la",
            ],
        )

    def test_heavy_nested_reuses_held_slot_directly(self):
        with patch.dict(os.environ, {"HEAVY_HELD": "1"}), patch.object(m.os, "execvp") as execvp:
            m.run_cli(["heavy", "pytest", "-q"])
        execvp.assert_called_once_with("pytest", ["pytest", "-q"])

    def test_heavy_acquires_both_slots_sets_heavy_held_and_clears_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            slots = (Path(tmp) / "heavy-slot.1.lock", Path(tmp) / "heavy-slot.2.lock")
            seen_env = {}
            seen_cmd = []

            def fake_subproc(cmd, env=None, **_options):
                seen_cmd.extend(cmd)
                seen_env.update(env or {})
                for s in slots:
                    assert str(os.getpid()) in Path(f"{s}.owner").read_text()
                return subprocess.CompletedProcess(cmd, 0)

            env_clean = {k: v for k, v in os.environ.items() if k != "HEAVY_HELD"}
            with (
                patch.dict(os.environ, env_clean, clear=True),
                patch.object(m, "HEAVY_SLOTS", slots),
                patch.object(m.subprocess, "run", side_effect=fake_subproc),
            ):
                rc = m.run_cli(["heavy", "echo", "ok"])

            assert rc == 0
            assert seen_cmd == ["echo", "ok"]
            assert seen_env.get("HEAVY_HELD") == "1"
            for s in slots:
                assert Path(f"{s}.owner").read_text() == ""

    def test_heavy_logs_queued_holders_when_slot_is_contended(self):
        with tempfile.TemporaryDirectory() as tmp:
            slots = (Path(tmp) / "heavy-slot.1.lock", Path(tmp) / "heavy-slot.2.lock")
            Path(f"{slots[0]}.owner").write_text("999 12:00:00 w2 /work :: cargo test\n")

            real_flock = fcntl.flock
            attempts = {"n": 0}

            def fake_flock(fd, op):
                if op & fcntl.LOCK_NB and attempts["n"] == 0:
                    attempts["n"] += 1
                    raise BlockingIOError("contended")
                return real_flock(fd, op)

            stderr = io.StringIO()
            env_clean = {k: v for k, v in os.environ.items() if k != "HEAVY_HELD"}
            with (
                patch.dict(os.environ, env_clean, clear=True),
                patch.object(m, "HEAVY_SLOTS", slots),
                patch.object(m.fcntl, "flock", side_effect=fake_flock),
                patch.object(m, "subprocess") as subproc,
                patch.object(sys, "stderr", stderr),
            ):
                subproc.run.return_value = subprocess.CompletedProcess(["true"], 0)
                rc = m.run_cli(["heavy", "true"])

            assert rc == 0
            assert stderr.getvalue() == "[heavy] waiting for: cargo test (since 12:00:00)\n"


class ScopedRunTests(unittest.TestCase):
    def test_build_and_agent_outside_t3_slice(self):
        for kind, mem_high, mem_max in (("build", "3G", "4G"), ("agent", "1500M", "2500M")):
            with (
                self.subTest(kind=kind),
                patch.object(m, "_current_cgroup", return_value="/user.slice/user-1000.slice/session-1.scope"),
                patch.object(m.shutil, "which", return_value="/usr/bin/env"),
                patch.object(m.os, "execvp") as execvp,
            ):
                m.run_cli([kind, "--", "env", "FOO=1"])

            execvp.assert_called_once_with(
                "systemd-run",
                [
                    "systemd-run",
                    "--user",
                    "--scope",
                    "--quiet",
                    f"--slice=devbox-{kind}s.slice",
                    "-p",
                    f"MemoryHigh={mem_high}",
                    "-p",
                    f"MemoryMax={mem_max}",
                    "-p",
                    "MemorySwapMax=1G",
                    "-p",
                    "CPUQuota=200%",
                    "-p",
                    "TasksMax=256",
                    "--",
                    "/usr/bin/env",
                    "FOO=1",
                ],
            )

    def test_build_and_agent_inside_t3_agents_slice_binds_parent_scope(self):
        cgroup = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-t3code-agents.slice/t3-run-42.scope"
        for kind, mem_high, mem_max in (("build", "3G", "4G"), ("agent", "1500M", "2500M")):
            with (
                self.subTest(kind=kind),
                patch.object(m, "_current_cgroup", return_value=cgroup),
                patch.object(m.shutil, "which", return_value="/usr/bin/make"),
                patch.object(m.os, "execvp") as execvp,
            ):
                m.run_cli([kind, "make", "-j2"])

            execvp.assert_called_once_with(
                "systemd-run",
                [
                    "systemd-run",
                    "--user",
                    "--scope",
                    "--quiet",
                    f"--slice=app-t3code-agents-devbox-{kind}s.slice",
                    "-p",
                    f"MemoryHigh={mem_high}",
                    "-p",
                    f"MemoryMax={mem_max}",
                    "-p",
                    "MemorySwapMax=1G",
                    "-p",
                    "CPUQuota=200%",
                    "-p",
                    "TasksMax=256",
                    "-p",
                    "BindsTo=t3-run-42.scope",
                    "-p",
                    "After=t3-run-42.scope",
                    "--",
                    "/usr/bin/make",
                    "-j2",
                ],
            )


class AwakeAndSleeplessTests(unittest.TestCase):
    def test_awake_no_args_blocks_until_interrupted(self):
        with patch.object(m.os, "execvp") as execvp:
            m.awake_cli([])
        execvp.assert_called_once_with(
            "systemd-inhibit",
            [
                "systemd-inhibit",
                "--what=sleep:idle:shutdown:handle-lid-switch",
                "--who=sleepless",
                "--why=user requested 24/7 awake",
                "--mode=block",
                "sleep",
                "infinity",
            ],
        )

    def test_awake_command_wraps_with_systemd_inhibit(self):
        with patch.object(m.os, "execvp") as execvp:
            m.awake_cli(["--", "npm", "run", "build"])
        execvp.assert_called_once_with(
            "systemd-inhibit",
            [
                "systemd-inhibit",
                "--what=sleep:idle:shutdown:handle-lid-switch",
                "--who=sleepless",
                "--why=user requested 24/7 awake",
                "--mode=block",
                "npm",
                "run",
                "build",
            ],
        )

    def test_awake_on_and_off_manage_logind_and_gsettings(self):
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(m.os, "geteuid", return_value=1000), patch.object(m.subprocess, "run", side_effect=fake_run):
            assert m.awake_cli(["--on"]) == 0

        assert ["sudo", "mkdir", "-p", "/etc/systemd/logind.conf.d"] in calls
        assert [
            "sudo",
            "install",
            "-Dm644",
            str(ROOT / "assets/systemd/sleepless.conf"),
            str(m.SLEEPLESS_CONF_DEST),
        ] in calls
        gsettings_calls = [c for c in calls if c[0] == "/usr/bin/gsettings"]
        assert len(gsettings_calls) == len(m.GSETTINGS_KEYS)

        calls.clear()
        with patch.object(m.os, "geteuid", return_value=1000), patch.object(m.subprocess, "run", side_effect=fake_run):
            assert m.awake_cli(["--off"]) == 0
        assert calls == [
            ["sudo", "rm", "-f", str(m.SLEEPLESS_CONF_DEST)],
            *[
                ["/usr/bin/gsettings", "reset", schema, key]
                for schema, key, _value in m.GSETTINGS_KEYS
            ],
        ]

    def test_configure_and_verify_sleepless(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = copy.deepcopy(devbox_config.DEFAULTS)
            with patch.object(m.Path, "home", return_value=Path(home)):
                with pytest.raises(RuntimeError):
                    m.verify_sleepless(cfg)
                m.configure_sleepless(cfg, "cli")
                installed = Path(home) / ".local/bin/sleepless"
                assert installed.is_file()
                assert installed.stat().st_mode & 493 == 493
                m.verify_sleepless(cfg)

                cfg["sleepless"]["mode"] = "always-on"
                with patch.object(m, "set_persistent_awake") as toggle:
                    m.configure_sleepless(cfg, "power")
                toggle.assert_called_once_with(True)

                cfg["sleepless"]["mode"] = "normal"
                with patch.object(m, "set_persistent_awake") as toggle:
                    m.configure_sleepless(cfg, "power")
                toggle.assert_called_once_with(False)

    def test_default_heavy_slots_uses_user_owned_runtime_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / "run-user"
            runtime_dir.mkdir(mode=0o700)
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime_dir)}, clear=False):
                slots = m._default_heavy_slots()
            assert slots[0].parent == runtime_dir
            assert slots[1].parent == runtime_dir


if __name__ == "__main__":
    unittest.main()
