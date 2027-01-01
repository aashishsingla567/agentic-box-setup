"""Desktop blocker alerts and idempotent Claude Code flow hook installation."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from devbox.config import ROOT, load_config, managed_write

ALERT_EVENTS = ("question", "permission", "rewrite-blocked", "ready")

HOOK_SPECS: tuple[tuple[str, str | None], ...] = (
    ("PreToolUse", "Bash|AskUserQuestion"),
    ("Notification", "permission_prompt|elicitation_dialog|elicitation_url_dialog|agent_needs_input"),
    ("UserPromptSubmit", None),
    ("SubagentStart", None),
)


def alert(event: str, session: str = "", cwd: str = "", dry_run: bool = False) -> None:
    """Record a bounded local alert and notify on desktop when not in dry-run mode."""
    if event not in ALERT_EVENTS:
        raise ValueError(f"Unsupported alert event: {event}")
    state = Path.home() / ".local/state/agentic-flow-recovery"
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(f"{session}:{event}".encode()).hexdigest()[:24]
    with (state / "alerts.lock").open("a") as lock:
        if not dry_run:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            stamp = state / (key + ".stamp")
            if stamp.exists() and time.time() - stamp.stat().st_mtime < 15:
                return
            stamp.touch()
        record = {
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event": event,
            "session": session,
            "workspace": Path(cwd).name if cwd else "",
            "dry_run": dry_run,
        }
        # Deliberately omit prompts, commands, credentials, and hook input.
        with (state / "alerts.jsonl").open("a") as log:
            Path(log.name).chmod(0o600)
            log.write(json.dumps(record) + "\n")
    if dry_run:
        return

    title = "T3 Code: ACTION REQUIRED"
    body = {
        "question": "An agent needs an answer. Open T3 Code and check pending questions.",
        "permission": "An agent needs permission. Open T3 Code and check approvals.",
        "rewrite-blocked": "An agent could not reformulate a blocked command. Check T3 Code.",
        "ready": "Approval recovery and front-loaded question instructions are installed.",
    }.get(event, "An agent needs your attention. Open T3 Code.")
    if event == "ready":
        title = "T3 Code: agentic setup ready"

    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")

    commands: list[list[str]] = []
    if shutil.which("notify-send"):
        commands.append(["notify-send", "--app-name=T3 Code", "--urgency=critical", title, body])
    sound = Path("/usr/share/sounds/freedesktop/stereo/dialog-warning.oga")
    player = shutil.which("pw-play") or shutil.which("paplay")
    runtime_dir = Path(env.get("XDG_RUNTIME_DIR", ""))
    has_audio_sink = bool(
        env.get("PULSE_SERVER")
        or (runtime_dir / "pipewire-0").exists()
        or (runtime_dir / "pulse" / "native").exists()
    )
    if player and sound.exists() and has_audio_sink:
        commands.append([player, str(sound)])

    has_timeout = bool(shutil.which("timeout"))
    for command in commands:
        if has_timeout:
            command = ["timeout", "3s", *command]
        with contextlib.suppress(OSError):
            subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )


def _hook_paths(home: Path) -> tuple[Path, Path, str]:
    hook_script = home / ".claude/hooks/agentic-flow.py"
    settings_path = home / ".claude/settings.json"
    command = f"/usr/bin/python3 {hook_script}"
    return hook_script, settings_path, command


def _atomic_write_json(path: Path, data: dict) -> None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing to overwrite symlinked settings file: {path}")
    for parent in path.parents:
        if parent.is_symlink():
            raise RuntimeError(f"Refusing to write under symlinked directory: {parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2) + "\n").encode()
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".devbox-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        Path(tmp_name).replace(path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _has_registered_hook(entries: list, command: str) -> bool:
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for hook in entry.get("hooks") or []:
            if isinstance(hook, dict) and hook.get("command") == command:
                return True
    return False


def configure_hooks(cfg: dict) -> None:
    """Install agentic-flow.py and register Claude hooks when hooks.claude_flow is enabled."""
    if not (cfg.get("hooks") or {}).get("claude_flow"):
        print("The Claude hooks are off. Turn them on with --set hooks.claude_flow=true")
        return
    home = Path.home()
    src = ROOT / "assets/hooks/agentic-flow.py"
    if not src.is_file():
        raise RuntimeError(f"Missing hook asset: {src}")
    hook_script, settings_path, command = _hook_paths(home)
    managed_write(hook_script, src.read_bytes(), 0o755)

    if settings_path.is_symlink():
        raise RuntimeError(f"Refusing to modify symlinked settings file: {settings_path}")
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except ValueError as exc:
            raise RuntimeError(f"Existing {settings_path} is not valid JSON") from exc
        if not isinstance(settings, dict):
            raise RuntimeError(f"Existing {settings_path} root must be a JSON object")
    else:
        settings = {}

    hooks_section = settings.setdefault("hooks", {})
    if not isinstance(hooks_section, dict):
        raise RuntimeError(f"Existing {settings_path} 'hooks' entry must be a JSON object")

    changed = False
    for event_name, matcher in HOOK_SPECS:
        entries = hooks_section.setdefault(event_name, [])
        if not isinstance(entries, list):
            raise RuntimeError(f"Existing {settings_path} hooks.{event_name} must be a list")
        if not _has_registered_hook(entries, command):
            new_entry: dict[str, object] = {}
            if matcher is not None:
                new_entry["matcher"] = matcher
            new_entry["hooks"] = [{"type": "command", "command": command, "timeout": 3}]
            entries.append(new_entry)
            changed = True

    if changed or not settings_path.exists():
        _atomic_write_json(settings_path, settings)


def verify_hooks(cfg: dict) -> None:
    """Verify agentic-flow hook installation and settings registration when enabled."""
    if not (cfg.get("hooks") or {}).get("claude_flow"):
        print("The Claude hooks are off.")
        return
    home = Path.home()
    hook_script, settings_path, command = _hook_paths(home)
    if not hook_script.is_file():
        raise RuntimeError(f"Missing hook script: {hook_script}")
    if not settings_path.is_file():
        raise RuntimeError(f"Missing Claude settings file: {settings_path}")
    try:
        settings = json.loads(settings_path.read_text())
    except ValueError as exc:
        raise RuntimeError(f"Invalid JSON in {settings_path}") from exc
    hooks_section = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks_section, dict):
        raise RuntimeError(f"Missing hooks configuration in {settings_path}")
    for event_name, _ in HOOK_SPECS:
        entries = hooks_section.get(event_name)
        if not isinstance(entries, list) or not _has_registered_hook(entries, command):
            raise RuntimeError(f"Missing {event_name} hook registration for {hook_script}")
    print("The Claude hooks are installed and on.")


def _run_alert_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="devbox alert", description="Emit local desktop alerts for agent blockers.")
    parser.add_argument("event", choices=ALERT_EVENTS)
    parser.add_argument("--session", default="")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--dry-run", action="store_true")
    ns = parser.parse_args(argv)
    alert(ns.event, ns.session, ns.cwd, ns.dry_run)
    return 0


def _run_hooks_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="devbox hooks", description="Install and verify Claude flow hooks.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--profile", default=None)
        p.add_argument("--config", action="append", default=[])
        p.add_argument("--set", dest="overrides", action="append", default=[])
    ns = parser.parse_args(argv)
    cfg = load_config(profile=ns.profile, config_files=ns.config, overrides=ns.overrides)
    if ns.command == "install":
        configure_hooks(cfg)
    else:
        verify_hooks(cfg)
    return 0


def run_cli(argv: list[str] | None = None) -> int:
    """Dispatch ``devbox alert ...`` and ``devbox hooks {install,verify}`` CLI commands."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "alert":
        return _run_alert_cli(args_list[1:])
    if args_list and args_list[0] == "hooks":
        return _run_hooks_cli(args_list[1:])
    if args_list and args_list[0] in ALERT_EVENTS:
        return _run_alert_cli(args_list)
    if args_list and args_list[0] in ("install", "verify"):
        return _run_hooks_cli(args_list)
    if not args_list:
        return _run_hooks_cli([])
    if any(flag in args_list for flag in ("--session", "--cwd", "--dry-run")):
        return _run_alert_cli(args_list)
    return _run_hooks_cli(args_list)


if __name__ == "__main__":
    sys.exit(run_cli())
