"""What a person reads when they run `devbox`."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from devbox import cli, health, proxy, startup, storage, tailnet

GIB = 1024**3
PROGRAM = Path(__file__).resolve().parents[1] / "bin/devbox"


@pytest.fixture
def commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Puts stub commands first in PATH."""
    folder = tmp_path / "stubs"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")

    def stub(name: str, body: str) -> None:
        path = folder / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    return stub


def machine(**changes: Any) -> dict[str, Any]:
    """The status of a healthy machine, with some changes."""
    status: dict[str, Any] = {
        "overall": "ready",
        "checks": {
            "proxy": {"state": "ok", "detail": "ready, 45 models"},
            "tailnet": {"state": "ok", "detail": "online, key valid for 45 h", "warning": None},
        },
        "failed_user_units": [],
        "zswap_enabled": True,
        "storage": {"warnings": [], "filesystems": [{"device": 1, "available": 220 * GIB, "total": 468 * GIB}]},
    }
    return status | changes


def show(monkeypatch: pytest.MonkeyPatch, status: dict[str, Any], *command: str) -> int:
    monkeypatch.setattr(health, "collect_status", lambda **_: status)
    return cli.main(list(command))


def test_status_of_a_healthy_machine(monkeypatch, capsys):
    assert show(monkeypatch, machine(), "status") == 0
    assert capsys.readouterr().out == (
        "ok    proxy      ready, 45 models\n"
        "ok    tailscale  online, key valid for 45 h\n"
        "ok    disk       220 GiB free of 468 GiB\n"
        "\n"
        "READY\n"
    )


def test_status_puts_the_command_to_run_on_its_own_line(monkeypatch, capsys):
    broken = machine(
        overall="degraded",
        checks={"t3": {"state": "fail", "detail": "does not answer. Run: systemctl --user restart t3code"}},
        storage={"warnings": ["memory is low"], "filesystems": []},
    )
    assert show(monkeypatch, broken, "status") == 1
    assert capsys.readouterr().out == (
        "FAIL  t3         does not answer\n"
        "                 Run: systemctl --user restart t3code\n"
        "warn  machine    memory is low\n"
        "\n"
        "NOT READY: 1 failed, 1 to look at\n"
    )


def test_a_failed_unit_comes_with_the_way_to_fix_it(monkeypatch, capsys):
    units = ["tailnet-renew.service", "dev-storage-check.service"]
    assert show(monkeypatch, machine(overall="degraded", failed_user_units=units), "status") == 1
    out = capsys.readouterr().out
    assert "tailnet-renew.service failed\n                 Run: devbox doctor --fix\n" in out
    assert "Run: journalctl --user -u dev-storage-check.service -n 50\n" in out


def test_a_slow_t3_does_not_break_the_report(monkeypatch, capsys):
    def slow(argv, **_):
        raise subprocess.TimeoutExpired(argv, 8)

    monkeypatch.setattr(health.shutil, "which", lambda _: "/usr/bin/t3")
    monkeypatch.setattr(health.subprocess, "run", slow)
    assert show(monkeypatch, machine(), "status", "--json") == 0
    assert json.loads(capsys.readouterr().out)["t3_status"] is None


def test_a_nearly_full_disk_is_not_also_called_ok(monkeypatch, capsys):
    full = {"device": 1, "available": 9 * GIB, "total": 468 * GIB, "low": True}
    status = machine(storage={"warnings": ["the disk at / is almost full"], "filesystems": [full]})
    assert show(monkeypatch, status, "status") == 0
    out = capsys.readouterr().out
    assert "ok    disk" not in out
    assert "warn  machine    the disk at / is almost full\n" in out


def test_doctor_lists_only_what_is_wrong(monkeypatch, capsys):
    assert show(monkeypatch, machine(), "doctor") == 0
    assert capsys.readouterr().out == "Nothing is wrong.\n"

    low = machine(storage={"warnings": ["memory is low"], "filesystems": []})
    assert show(monkeypatch, low, "doctor") == 0
    assert capsys.readouterr().out == "warn  machine    memory is low\n\nREADY, 1 to look at\n"


@pytest.mark.parametrize(
    ("terminal", "no_color", "colored"), [(True, None, True), (True, "1", False), (False, None, False)]
)
def test_only_a_terminal_gets_color(monkeypatch, terminal, no_color, colored):
    screen = io.StringIO()
    monkeypatch.setattr(screen, "isatty", lambda: terminal)
    monkeypatch.setattr(sys, "stdout", screen)
    monkeypatch.delenv("NO_COLOR", raising=False)
    if no_color:
        monkeypatch.setenv("NO_COLOR", no_color)
    show(monkeypatch, machine(), "status")
    assert ("\033[" in screen.getvalue()) == colored


@pytest.mark.parametrize(
    ("disabled", "linger", "message"),
    [
        ("t3code", "yes", "t3code does not start by itself. Run: systemctl --user enable --now t3code"),
        ("none", "no", "nothing starts until you sign in. Run: loginctl enable-linger"),
    ],
)
def test_services_that_do_not_start_are_explained(commands, disabled, linger, message):
    commands(
        "systemctl",
        f"""case "$*" in
  *is-enabled*{disabled}*) echo disabled; exit 1 ;;
  *is-active*) echo active ;;
  *) echo enabled ;;
esac""",
    )
    commands("loginctl", f"echo {linger}")
    with pytest.raises(RuntimeError) as error:
        health._check_units()
    assert str(error.value) == message


def test_a_stopped_service_is_explained(commands):
    commands("systemctl", 'case "$*" in *is-active*) echo failed; exit 3 ;; *) echo enabled ;; esac')
    with pytest.raises(RuntimeError, match=r"^cli-proxy-api is not running\. Run: systemctl --user restart"):
        health._check_units()


def test_servers_that_do_not_answer_are_explained():
    with pytest.raises(
        RuntimeError, match=r"^does not answer on port 9\. Run: systemctl --user restart cli-proxy-api$"
    ):
        health._check_proxy(9)
    with pytest.raises(RuntimeError, match=r"^does not answer on port 9\. Run: systemctl --user restart t3code$"):
        health._check_t3(9)


@pytest.mark.parametrize(("hours", "level"), [(45.4, "ok"), (10.0, "warn")])
def test_health_warns_only_when_the_renewal_is_late(monkeypatch, capsys, commands, hours, level):
    commands("systemctl", "echo enabled")
    info = {"online": True, "backend_state": "Running", "hours_remaining": hours, "health": []}
    monkeypatch.setattr(tailnet, "tailnet_status", lambda **_: info)
    for name in ("_check_proxy", "_check_units", "_check_t3", "_check_power"):
        monkeypatch.setattr(health, name, lambda *_: "fine")
    assert cli.main(["health"]) == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if "tailscale" in line)
    assert row.split()[0] == level
    assert f"{hours:.0f} h" in row


def test_health_says_what_failed(monkeypatch, capsys):
    def down(_port: int) -> str:
        raise RuntimeError("does not answer. Run: fix-it")

    monkeypatch.setattr(health, "_check_proxy", down)
    assert cli.main(["health", "--proxy-ready"]) == 1
    assert capsys.readouterr().err == "FAIL  proxy      does not answer\n                 Run: fix-it\n"


@pytest.fixture
def disk(monkeypatch, tmp_path):
    report = {
        "filesystems": [{"path": "/", "device": 1, "available": 220 * GIB, "total": 468 * GIB}],
        "resources": {"memory_available": 5 * GIB, "memory_total": 16 * GIB},
        "warnings": ["agent state uses 17 GiB, over its 4 GiB budget"],
        "cached_allocations": {"agent-state": 17 * GIB, "git-history": 3 * GIB, "containers": 1000},
        "audited": "2026-12-19T04:27:00+00:00",
    }
    monkeypatch.setattr(storage, "check", lambda _: report)
    monkeypatch.setattr(storage, "STATE", tmp_path)
    monkeypatch.setattr(storage, "CONFIG", tmp_path / "config.json")
    return report


@pytest.mark.usefixtures("disk")
def test_storage_status_is_readable(capsys):
    assert cli.main(["storage", "status"]) == 1
    assert capsys.readouterr().out == (
        "ok    disk       220 GiB free of 468 GiB\n"
        "ok    memory     5.0 GiB available of 16 GiB\n"
        "warn  machine    agent state uses 17 GiB, over its 4 GiB budget\n"
        "\n"
        "Space used, measured on 19 Dec:\n"
        "    17 GiB  agent state\n"
        "   3.0 GiB  git history\n"
    )


def test_storage_status_still_gives_json(capsys, disk):
    assert cli.main(["storage", "status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == disk


CLEANED = {"apply": False, "planned_bytes": 3 * GIB, "removed_bytes": 0, "files": 1200, "errors": [], "skipped": []}


@pytest.mark.usefixtures("disk")
@pytest.mark.parametrize(
    ("result", "command", "text"),
    [
        (
            {},
            [],
            "1200 old cache files can go, which frees 3.0 GiB. Nothing was removed.\n"
            "Run: devbox storage clean --apply\n",
        ),
        ({"files": 0, "planned_bytes": 0}, [], "There are no old cache files to remove.\n"),
        ({"apply": True, "removed_bytes": 2 * GIB}, ["--apply"], "Removed old cache files and freed 2.0 GiB.\n"),
        ({"apply": True, "skipped": ["memory is low"]}, ["--apply"], "Skipped cleaning: memory is low.\n"),
    ],
)
def test_storage_clean_says_what_happened(monkeypatch, capsys, result, command, text):
    monkeypatch.setattr(storage, "clean", lambda *_: CLEANED | result)
    assert cli.main(["storage", "clean", *command]) == 0
    assert capsys.readouterr().out == text


@pytest.mark.parametrize(
    ("changes", "row"),
    [
        ({}, "ok    proxy      version 8.1.37 answers on port 8317\n"),
        ({"installed": False}, "FAIL  proxy      not installed\n"),
        ({"service_state": "failed"}, "FAIL  proxy      the service is failed\n"),
        ({"ready": False}, "FAIL  proxy      runs on port 8317, but offers no models\n"),
    ],
)
def test_proxy_status(capsys, changes, row):
    info = {"installed": True, "version": "8.1.37", "service_state": "active", "port": 8317, "ready": True}
    proxy.show_status(info | changes)
    assert capsys.readouterr().out.startswith(row)


def test_proxy_rank_is_a_table(capsys, tmp_path):
    accounts = [{"name": "claude-a.json", "provider": "claude", "priority": 1}]
    (tmp_path / "accounts.json").write_text(json.dumps({"files": accounts}))
    code = cli.main(["proxy", "rank", "--from-file", str(tmp_path / "accounts.json"), "--auth-dir", str(tmp_path)])
    header, row, blank, summary = capsys.readouterr().out.splitlines()
    assert code == 0
    assert header.split() == ["Order", "State", "Used", "Resets", "Account"]
    assert row.split()[0] == "1"
    assert row.endswith("claude-a.json")
    assert blank == ""
    assert summary == "The order is already right."


def test_tailnet_status(monkeypatch, capsys, commands):
    commands(
        "tailscale", """echo '{"BackendState": "Running", "Self": {"Online": true, "DNSName": "box.example.net."}}'"""
    )
    monkeypatch.setattr(tailnet, "_systemd_unit_state", lambda _: {"active": "active"})
    assert cli.main(["tailnet", "status"]) == 0
    assert capsys.readouterr().out == (
        "ok    tailscale  online, the key does not expire\nok    address    box.example.net\n"
    )


STARTED = {
    "state": "ready",
    "home": {"state": "unlocked"},
    "network": {"state": "reachable"},
    "proxy": {"state": "ready"},
    "t3": {"state": "ready"},
    "tailnet": {"state": "online", "hours_remaining": 45.4},
    "remote": {"state": "edge-connected"},
    "recovery": [],
}


def test_startup_report_when_ready(capsys):
    startup.show_startup(STARTED)
    assert capsys.readouterr().out == (
        "ok    home       unlocked\n"
        "ok    network    online\n"
        "ok    proxy      ready\n"
        "ok    t3         ready\n"
        "ok    tailscale  online, key valid for 45 h\n"
        "ok    remote     T3 Connect is connected. Signing in from outside is not tested\n"
        "\n"
        "READY\n"
    )


def test_startup_report_when_locked(capsys):
    waiting = {"state": "not-checked"}
    locked = {"state": "locked", "home": {"state": "locked"}, "proxy": waiting, "recovery": ["agentic-startup unlock"]}
    startup.show_startup(STARTED | locked)
    out = capsys.readouterr().out
    assert "FAIL  home       locked\n" in out
    assert "warn  proxy      not checked\n" in out
    assert out.endswith("\nLOCKED\nNext: agentic-startup unlock\n")


def test_a_group_without_a_command_shows_its_status(monkeypatch):
    seen = []
    monkeypatch.setattr(proxy, "run_cli", lambda argv: seen.append(argv) or 0)
    assert cli.main(["proxy"]) == 0
    assert seen == [["status"]]


def test_a_typo_gets_a_suggestion_instead_of_the_whole_help(capsys):
    assert cli.main(["stauts"]) == 2
    assert (
        capsys.readouterr().err == "devbox: there is no command `stauts`. Did you mean `status`?\nRun: devbox --help\n"
    )


def test_plan_groups_the_steps(capsys):
    assert cli.main(["setup", "--plan", "--only", "runtime.proxy"]) == 0
    out = capsys.readouterr().out
    assert "configure  runtime.proxy\n" in out
    assert out.endswith("Nothing was changed.\nRun: devbox setup --apply, with the same options\n")


@pytest.mark.parametrize("command", ["heavy", "build", "agent"])
def test_help_after_a_run_command_is_not_run_as_a_command(capsys, command):
    assert cli.main(["run", command, "--help"]) == 0
    assert "usage: devbox run" in capsys.readouterr().out


def test_a_reader_that_stops_early_causes_no_error():
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w") as closed:
        result = subprocess.run(
            [str(PROGRAM), "--help"], env=None, stdout=closed, stderr=subprocess.PIPE, text=True, check=False
        )
    assert result.stderr == ""


@pytest.mark.parametrize("command", ["status", "doctor", "health", "proxy", "tailnet", "storage"])
def test_no_report_shows_python_or_json(tmp_path, command):
    """Runs the real program on a home that has nothing installed."""
    result = subprocess.run(
        [str(PROGRAM), command],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    text = result.stdout + result.stderr
    assert text
    for noise in ("Traceback", "Errno", "Command '", "urlopen", "{", "True", "None"):
        assert noise not in text
