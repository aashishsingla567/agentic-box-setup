#!/usr/bin/python3
"""Resource-bounded command wrappers (heavy, build, agent) and sleepless inhibitor.

Python 3.10+ standard library only.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent

HEAVY_SLOTS: tuple[Path, Path] | None = None
SLEEPLESS_CONF_DEST = Path("/etc/systemd/logind.conf.d/sleepless.conf")
GSETTINGS_BIN = "/usr/bin/gsettings"
GSETTINGS_KEYS = (
    ("org.cinnamon.settings-daemon.plugins.power", "lid-close-ac-action", "nothing"),
    ("org.cinnamon.settings-daemon.plugins.power", "lid-close-battery-action", "nothing"),
    ("org.gnome.settings-daemon.plugins.power", "lid-close-ac-action", "nothing"),
    ("org.gnome.settings-daemon.plugins.power", "lid-close-battery-action", "nothing"),
    ("org.gnome.settings-daemon.plugins.power", "sleep-inactive-ac-type", "nothing"),
    ("org.gnome.settings-daemon.plugins.power", "sleep-inactive-battery-type", "nothing"),
)

_INHIBIT_WHAT = "sleep:idle:shutdown:handle-lid-switch"


def _run(*args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(list(args), check=False)
    if result.returncode:
        raise RuntimeError(Path(args[0]).name + " failed")
    return result


def _usage_error(message: str) -> None:
    print(f"devbox run: {message}", file=sys.stderr)
    raise SystemExit(2)


def _current_cgroup() -> str:
    try:
        lines = Path("/proc/self/cgroup").read_text().strip().splitlines()
    except OSError:
        return ""
    if not lines:
        return ""
    return lines[0].split(":", 2)[-1]


def _read_slot_holders(slots: tuple[Path, Path]) -> str:
    holders = []
    for slot in slots:
        owner = Path(f"{slot}.owner")
        try:
            text = owner.read_text().strip()
        except OSError:
            continue
        if text:
            holders.append(text)
    return ";".join(holders)


def _write_owner(slot: Path, pid: int, command: list[str]) -> None:
    owner = Path(f"{slot}.owner")
    note = f"{pid} {time.strftime('%H:%M:%S')} w2 {os.getcwd()} :: {' '.join(command)}\n"
    try:
        owner.write_text(note)
    except OSError:
        pass


def _clear_owner(slot: Path, pid: int) -> None:
    owner = Path(f"{slot}.owner")
    try:
        if owner.is_file() and owner.read_text().startswith(f"{pid} "):
            owner.write_text("")
    except OSError:
        pass


def _default_heavy_slots() -> tuple[Path, Path]:
    uid = os.getuid()
    runtime_env = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    runtime_dir = Path(runtime_env)
    if runtime_dir.is_dir() and not runtime_dir.is_symlink():
        try:
            st = runtime_dir.stat()
            if st.st_uid == uid and (st.st_mode & 0o077) == 0:
                return (runtime_dir / "devbox-heavy-slot.1.lock", runtime_dir / "devbox-heavy-slot.2.lock")
        except OSError:
            pass
    fallback_dir = Path(tempfile.gettempdir()) / f"devbox-run-{uid}"
    if fallback_dir.is_symlink():
        raise RuntimeError(f"Refusing symlinked lock directory: {fallback_dir}")
    fallback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fallback_dir.chmod(0o700)
    st = fallback_dir.stat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise RuntimeError(f"Unsafe lock directory ownership: {fallback_dir}")
    return (fallback_dir / "heavy-slot.1.lock", fallback_dir / "heavy-slot.2.lock")


def run_heavy(argv: list[str]) -> int:
    """Serialize heavy commands via flock slots, or run bounded --light diagnostics."""
    args = list(argv)
    light = False
    if args[:1] == ["--light"]:
        light = True
        args = args[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        _usage_error("heavy --light requires a command" if light else "heavy requires a command")

    if light:
        os.execvp(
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
                *args,
            ],
        )
        return 0  # pragma: no cover

    if os.environ.get("HEAVY_HELD"):
        os.execvp(args[0], args)
        return 0  # pragma: no cover

    slots = HEAVY_SLOTS if HEAVY_SLOTS is not None else _default_heavy_slots()
    pid = os.getpid()
    f1 = open(slots[0], "a")
    f2 = open(slots[1], "a")
    try:
        acquired = False
        try:
            fcntl.flock(f1.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(f2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                fcntl.flock(f1.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            pass

        if not acquired:
            holders = _read_slot_holders(slots)
            print(f"[heavy] queued; holders: {holders}", file=sys.stderr, flush=True)
            fcntl.flock(f1.fileno(), fcntl.LOCK_EX)
            fcntl.flock(f2.fileno(), fcntl.LOCK_EX)

        for slot in slots:
            _write_owner(slot, pid, args)

        env = {**os.environ, "HEAVY_HELD": "1"}
        try:
            result = subprocess.run(args, env=env, check=False)
            return result.returncode
        except FileNotFoundError:
            print(f"devbox run: command not found: {args[0]}", file=sys.stderr)
            return 127
        finally:
            for slot in slots:
                _clear_owner(slot, pid)
    finally:
        f2.close()
        f1.close()


def run_scoped(kind: str, argv: list[str]) -> int:
    """Run build or agent command inside a cgroup-bounded systemd user scope."""
    if kind not in ("build", "agent"):
        _usage_error(f"unknown scope kind: {kind}")
    command = list(argv[1:] if argv[:1] == ["--"] else argv)
    if not command:
        _usage_error("a command is required")
    binary = shutil.which(command[0])
    if not binary:
        _usage_error(f"command not found: {command[0]}")
    assert binary is not None
    command[0] = binary

    mem_high, mem_max = ("3G", "4G") if kind == "build" else ("1500M", "2500M")
    cgroup = _current_cgroup()
    inside_t3 = "app-t3code-agents" in cgroup
    prefix = "app-t3code-agents-devbox" if inside_t3 else "devbox"
    bindings: list[str] = []
    if inside_t3 and cgroup.rsplit("/", 1)[-1].endswith(".scope"):
        parent = cgroup.rsplit("/", 1)[-1]
        bindings = ["-p", f"BindsTo={parent}", "-p", f"After={parent}"]

    os.execvp(
        "systemd-run",
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            f"--slice={prefix}-{kind}s.slice",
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
            *bindings,
            "--",
            *command,
        ],
    )
    return 0  # pragma: no cover


def run_cli(argv: list[str] | None = None) -> int:
    """Entrypoint for `devbox run <heavy|build|agent> ...`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        _usage_error("subcommand required: heavy, build, or agent")
    if args[0] in ("-h", "--help"):
        print(
            "usage: devbox run {heavy [--light]|build|agent} [--] <command...>\n\n"
            "Subcommands:\n"
            "  heavy [--light] <cmd...>  Serialize heavy commands via flock slots (or bounded --light lane)\n"
            "  build <cmd...>            Run build command in devbox-builds.slice\n"
            "  agent <cmd...>            Run agent command in devbox-agents.slice"
        )
        return 0
    sub, rest = args[0], args[1:]
    if sub == "heavy":
        return run_heavy(rest)
    if sub in ("build", "agent"):
        return run_scoped(sub, rest)
    _usage_error(f"unknown subcommand: {sub}")
    return 2


def set_persistent_awake(enabled: bool) -> None:
    """Toggle persistent logind sleepless.conf and desktop power gsettings."""
    prefix = () if os.geteuid() == 0 else ("sudo",)
    if enabled:
        _run(*prefix, "mkdir", "-p", str(SLEEPLESS_CONF_DEST.parent))
        _run(*prefix, "install", "-Dm644", str(ROOT / "assets/systemd/sleepless.conf"), str(SLEEPLESS_CONF_DEST))
        print("logind policy applies after its next restart; no login sessions were interrupted.")
        for schema, key, value in GSETTINGS_KEYS:
            try:
                subprocess.run(
                    [GSETTINGS_BIN, "set", schema, key, value],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                pass
        print("24/7 mode ON — safe to close the lid")
    else:
        _run(*prefix, "rm", "-f", str(SLEEPLESS_CONF_DEST))
        print("logind policy applies after its next restart; no login sessions were interrupted.")
        print("24/7 mode OFF (system defaults)")


def awake_cli(argv: list[str] | None = None) -> int:
    """Entrypoint for `devbox awake [--on|--off|<cmd...>]`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(
            "usage: devbox awake [--on | --off | [--] <command...>]\n\n"
            "Without arguments, blocks sleep/idle/lid-switch until interrupted.\n"
            "With a command, inhibits sleep/idle/lid-switch for the duration of the command.\n"
            "With --on/--off, toggles persistent /etc/systemd/logind.conf.d/sleepless.conf."
        )
        return 0
    if args[:1] == ["--on"]:
        if len(args) != 1:
            print("devbox awake: --on takes no additional arguments", file=sys.stderr)
            raise SystemExit(2)
        set_persistent_awake(True)
        return 0
    if args[:1] == ["--off"]:
        if len(args) != 1:
            print("devbox awake: --off takes no additional arguments", file=sys.stderr)
            raise SystemExit(2)
        set_persistent_awake(False)
        return 0

    if args[:1] == ["--"]:
        cmd = args[1:]
        if not cmd:
            print("devbox awake: a command is required after --", file=sys.stderr)
            raise SystemExit(2)
    elif args:
        cmd = args
    else:
        cmd = ["sleep", "infinity"]

    os.execvp(
        "systemd-inhibit",
        [
            "systemd-inhibit",
            f"--what={_INHIBIT_WHAT}",
            "--who=sleepless",
            "--why=user requested 24/7 awake",
            "--mode=block",
            *cmd,
        ],
    )
    return 0  # pragma: no cover


def _install_sleepless_cli() -> Path:
    dest = Path.home() / ".local/bin/sleepless"
    if dest.is_symlink():
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    wrapper = f'#!/bin/sh\nexec /usr/bin/python3 "{ROOT / "bin/devbox"}" awake "$@"\n'.encode()
    fd, tmp_name = tempfile.mkstemp(prefix="sleepless.tmp-", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o755)
            stream.write(wrapper)
        os.replace(tmp_name, dest)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return dest


def configure_sleepless(cfg: dict, component: str) -> None:
    """Install sleepless CLI and optionally configure persistent power policy."""
    if component not in ("cli", "power"):
        raise ValueError("Unknown sleepless component: " + component)
    dest = _install_sleepless_cli()
    print(f"installed {dest}")
    if component == "cli":
        print("Power policy unchanged.")
        return
    mode = cfg["sleepless"]["mode"]
    if mode == "always-on":
        set_persistent_awake(True)
    elif mode == "normal":
        set_persistent_awake(False)
    elif mode == "unchanged":
        print("Power policy unchanged.")
    else:
        raise ValueError("Unknown sleepless mode: " + str(mode))


def verify_sleepless(cfg: dict) -> None:
    """Verify sleepless command presence and report configured power policy."""
    home = Path.home()
    if not (home / ".local/bin/sleepless").exists() and not (home / ".local/bin/devbox").exists():
        raise RuntimeError("sleepless command missing")
    print("sleepless: command installed; power policy " + cfg["sleepless"]["mode"])


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())
