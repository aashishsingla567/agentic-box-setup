"""Behavior of the compiled `devbox-health` program on faked machines."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = Path(os.environ.get("DEVBOX_HEALTH_BIN", ROOT / "build/devbox-health"))

pytestmark = pytest.mark.skipif(not PROGRAM.is_file(), reason="run health/build.sh first")

UNIT = "Id={id}\nActiveState={active}\nSubState={sub}\nUnitFileState=enabled\nFragmentPath={path}\n"
OURS = "/home/dev/.config/systemd/user/"


def key_expiry(hours: float) -> str:
    when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours, minutes=5)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def account(provider: str, **fields: object) -> dict[str, object]:
    return {"provider": provider, "status": "active", "disabled": False, "unavailable": False} | fields


class Machine:
    """A healthy machine, made of stub commands that a test replaces one at a time."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.output = ""
        self.bin = home / "stubs"
        self.bin.mkdir()
        proxy = home / ".config/cli-proxy-api"
        proxy.mkdir(parents=True)
        (proxy / "config.yaml").write_text('{\n  "port": 9317\n}\n')
        (proxy / "management-secret.txt").write_text("management-key\n")
        environment = home / ".config/environment.d"
        environment.mkdir()
        (environment / "cliproxy.conf").write_text("CLIPROXY_API_KEY='proxy-key'\n")
        for tool in ("claude", "codex", "agy", "node", "pnpm"):
            self.stub(tool, "")
        self.web()
        self.units(UNIT.format(id="t3code.service", active="active", sub="running", path=OURS + "t3code.service"))
        self.tailscale()
        self.stub("loginctl", "echo yes")
        self.stub("busctl", "echo 's \"ignore\"'")
        self.stub("gh", "exit 0")
        self.stub("ssh", "echo 'Hi dev! You have successfully authenticated.' >&2; exit 1")
        self.disk(space=53, inodes=9)
        self.stub("free", "printf 'x total used free shared cache available\\nMem: 16000 8000 1000 9 7000 7600\\n'")
        self.sensors(temperature=61000, mains=1)

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def answer(self, name: str, payload: object) -> None:
        (self.home / f"{name}.json").write_text(json.dumps(payload))

    def web(self, t3: str = "200", models: int = 3, accounts: list[dict[str, object]] | None = None) -> None:
        self.answer("models", {"data": [{"id": f"model-{n}"} for n in range(models)]})
        self.answer("accounts", {"files": [account("claude"), account("codex")] if accounts is None else accounts})
        self.stub(
            "curl",
            f"""config=$(/bin/cat)
case "$*" in
  *:3773/*) printf {t3} ;;
  *:9317/v1/models*) case "$config" in *"Bearer proxy-key"*) /bin/cat "$HOME/models.json" ;; esac ;;
  *:9317/v0/management/*) case "$config" in *"Bearer management-key"*) /bin/cat "$HOME/accounts.json" ;; esac ;;
esac""",
        )

    def units(self, user: str) -> None:
        (self.home / "units.txt").write_text(user)
        self.stub(
            "systemctl",
            """case "$*" in
  "--user show t3code"*) echo ;;
  "--user show"*) /bin/cat "$HOME/units.txt" ;;
  *is-enabled*) for unit; do case $unit in -*|is-*) ;; *) echo enabled ;; esac; done ;;
esac""",
        )

    def tailscale(self, online: bool = True, hours: float = 60) -> None:
        self.answer(
            "tailscale", {"BackendState": "Running", "Self": {"Online": online, "KeyExpiry": key_expiry(hours)}}
        )
        self.stub("tailscale", '/bin/cat "$HOME/tailscale.json"')

    def disk(self, space: int, inodes: int) -> None:
        self.stub("df", f"printf 'Use%% IUse%%\\n {space}%%   {inodes}%%\\n'")

    def sensors(self, temperature: int, mains: int) -> None:
        self.stub("cat", f'case "$*" in *thermal*) echo {temperature} ;; *power_supply*) echo {mains} ;; esac')

    def check(self) -> tuple[int, dict[str, tuple[str, str]]]:
        environment = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "USER": "dev"}
        result = subprocess.run([PROGRAM], env=environment, capture_output=True, text=True, timeout=30, check=False)
        self.output = result.stdout + result.stderr
        report = result.stdout.partition("\n\n")[0].replace("\n                 Run: ", ". Run: ")
        rows = [line.split(maxsplit=2) for line in report.splitlines()]
        return result.returncode, {name: (level, detail) for level, name, detail in rows}


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


def test_a_healthy_machine_passes_every_check(machine: Machine) -> None:
    code, rows = machine.check()
    assert code == 0, machine.output
    assert {level for level, _ in rows.values()} == {"ok"}, machine.output
    assert set(rows) == {
        *("t3", "proxy", "accounts", "tailscale", "github", "git", "tools"),
        *("services", "boot", "disk", "memory", "heat", "power"),
    }


def test_it_prints_no_secret(machine: Machine) -> None:
    machine.web(accounts=[account("claude", email="private@example.com", name="private-file")])
    _, rows = machine.check()
    assert rows["accounts"][0] == "ok"
    for secret in ("proxy-key", "management-key", "private"):
        assert secret not in machine.output


def test_t3_that_does_not_answer_fails_and_names_the_fix(machine: Machine) -> None:
    machine.web(t3="000")
    code, rows = machine.check()
    assert (code, rows["t3"][0]) == (1, "FAIL")
    assert "systemctl --user restart t3code" in rows["t3"][1]
    assert "\n                 Run: systemctl --user restart t3code\n" in machine.output


def test_a_proxy_without_models_fails(machine: Machine) -> None:
    machine.web(models=0)
    code, rows = machine.check()
    assert (code, rows["proxy"][0]) == (1, "FAIL")


def test_a_provider_with_every_account_out_of_quota_warns(machine: Machine) -> None:
    machine.web(
        accounts=[
            account("claude", cooldowns=[{"scope": "model", "reason": "quota"}]),
            account("claude", unavailable=True),
            account("codex", cooldowns=[]),
            account("codex", status="error"),
            account("meta", status="disabled", disabled=True),
        ]
    )
    code, rows = machine.check()
    level, detail = rows["accounts"]
    assert (code, level) == (0, "warn")
    assert "claude 0/2" in detail
    assert "codex 1/2" in detail
    assert "meta" not in detail


@pytest.mark.parametrize(("hours", "level"), [(60, "ok"), (24, "ok"), (23, "warn"), (-2, "FAIL")])
def test_the_tailscale_key_warns_a_day_before_it_expires(machine: Machine, hours: float, level: str) -> None:
    machine.tailscale(hours=hours)
    _, rows = machine.check()
    assert rows["tailscale"][0] == level


def test_the_hours_that_the_tailscale_key_has_left_are_right(machine: Machine) -> None:
    machine.tailscale(hours=24 * 500)
    _, rows = machine.check()
    assert "12000 h" in rows["tailscale"][1]


def test_tailscale_offline_fails(machine: Machine) -> None:
    machine.tailscale(online=False)
    code, rows = machine.check()
    assert (code, rows["tailscale"][0]) == (1, "FAIL")


def test_a_signed_out_github_fails(machine: Machine) -> None:
    machine.stub("gh", "exit 1")
    machine.stub("ssh", "echo 'Permission denied (publickey).' >&2; exit 255")
    code, rows = machine.check()
    assert (code, rows["github"][0], rows["git"][0]) == (1, "FAIL", "FAIL")


def test_a_missing_tool_is_named(machine: Machine) -> None:
    (machine.bin / "agy").unlink()
    code, rows = machine.check()
    assert (code, rows["tools"]) == (1, ("FAIL", "missing: agy"))


def test_failed_services_and_stopped_timers_are_named_unless_the_system_owns_them(machine: Machine) -> None:
    machine.units(
        "\n".join(
            [
                UNIT.format(id="renew.service", active="failed", sub="failed", path=OURS + "renew.service"),
                UNIT.format(id="stuck.timer", active="active", sub="elapsed", path=OURS + "stuck.timer"),
                UNIT.format(id="fine.timer", active="active", sub="waiting", path=OURS + "fine.timer"),
                UNIT.format(id="busy.timer", active="active", sub="running", path=OURS + "busy.timer"),
                UNIT.format(id="portal.service", active="failed", sub="failed", path="/usr/lib/systemd/user/p"),
            ]
        )
    )
    code, rows = machine.check()
    level, detail = rows["services"]
    assert (code, level) == (1, "FAIL")
    assert "renew.service" in detail
    assert "stuck.timer" in detail
    for healthy in ("fine", "busy", "portal"):
        assert healthy not in detail


def test_services_that_stop_at_logout_fail_the_boot_check(machine: Machine) -> None:
    machine.stub("loginctl", "echo no")
    code, rows = machine.check()
    assert (code, rows["boot"][0]) == (1, "FAIL")


@pytest.mark.parametrize(
    ("space", "inodes", "level"), [(84, 9, "ok"), (85, 9, "warn"), (95, 9, "FAIL"), (50, 95, "FAIL")]
)
def test_a_full_disk_warns_and_then_fails(machine: Machine, space: int, inodes: int, level: str) -> None:
    machine.disk(space, inodes)
    _, rows = machine.check()
    assert rows["disk"][0] == level


def test_little_free_memory_warns(machine: Machine) -> None:
    machine.stub("free", "printf 'x\\nMem: 16000 15000 100 9 700 900\\n'")
    code, rows = machine.check()
    assert (code, rows["memory"][0]) == (0, "warn")


def test_a_hot_machine_on_battery_warns(machine: Machine) -> None:
    machine.sensors(temperature=96000, mains=0)
    code, rows = machine.check()
    assert (code, rows["heat"][0], rows["power"]) == (0, "warn", ("warn", "on battery"))


def test_a_lid_that_suspends_the_machine_warns(machine: Machine) -> None:
    machine.stub("busctl", "echo 's \"suspend\"'")
    _, rows = machine.check()
    assert rows["power"][0] == "warn"


def test_a_command_that_hangs_fails_only_its_own_check(machine: Machine) -> None:
    machine.stub("gh", "exec sleep 60")
    code, rows = machine.check()
    assert (code, rows["github"][0], rows["git"][0]) == (1, "FAIL", "ok")


def test_unreadable_answers_fail_their_checks_and_do_not_stop_the_others(machine: Machine) -> None:
    for name in ("curl", "tailscale", "df", "free", "systemctl"):
        machine.stub(name, "echo '{\"broken'")
    code, rows = machine.check()
    failed = {name for name, (level, _) in rows.items() if level == "FAIL"}
    assert code == 1
    assert failed == {"t3", "proxy", "accounts", "tailscale", "services", "boot", "disk", "memory"}
    assert len(rows) == 13


def test_a_reader_that_stops_early_causes_no_error(machine: Machine) -> None:
    environment = {"HOME": str(machine.home), "PATH": f"{machine.bin}:/usr/bin:/bin"}
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "w") as closed:
        result = subprocess.run(
            [PROGRAM], env=environment, stdout=closed, stderr=subprocess.PIPE, text=True, check=False
        )
    assert result.stderr == ""
