"""Tailnet status inspection and browser/OIDC node-key renewal management."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from devbox.config import ROOT, load_config, managed_write, parse_env_file, run
from devbox.startup import show_row

OIDC_FILES = (
    "seed.mjs",
    "renew.mjs",
    "browser.mjs",
    "google-login.mjs",
    "package.json",
    "package-lock.json",
)

ALLOWED_TAILNET_ENV = {
    "TAILNET_ACCOUNT",
    "TAILNET_LOGIN_SERVER",
    "TAILNET_RENEW_WITHIN_HOURS",
    "TAILNET_CREDS_DIR",
    "BRAVE_BIN",
    "BRAVE_PROFILE",
}


def _resolve_node(home: Path | None = None) -> str:
    home = home or Path.home()
    managed_node = home / ".local/share/agentic-box/node/current/bin/node"
    if managed_node.is_file() and os.access(managed_node, os.X_OK):
        return str(managed_node)
    found = shutil.which("node")
    if found:
        return found
    raise RuntimeError("Node runtime not found; install base.node first")


def _systemd_unit_state(unit: str) -> dict[str, str]:
    if not shutil.which("systemctl"):
        return {"active": "unknown", "enabled": "unknown", "result": "unknown"}
    show = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            unit,
            "--property=ActiveState,SubState,Result,UnitFileState",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    props: dict[str, str] = {}
    if show.returncode == 0:
        for line in (show.stdout or "").splitlines():
            k, sep, v = line.partition("=")
            if sep:
                props[k.strip()] = v.strip()
    return {
        "active": props.get("ActiveState", "unknown"),
        "sub_state": props.get("SubState", "unknown"),
        "result": props.get("Result", "unknown"),
        "enabled": props.get("UnitFileState", "unknown"),
    }


def _parse_expiry_hours(key_expiry: str | None) -> float | None:
    # Tailscale writes the year 1 for a key that never expires.
    if not key_expiry or key_expiry.startswith("0001-"):
        return None
    try:
        iso = key_expiry[:-1] + "+00:00" if key_expiry.endswith("Z") else key_expiry
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        return round((dt - now).total_seconds() / 3600.0, 2)
    except ValueError:
        return None


def _read_tailnet_env(home: Path) -> dict[str, str]:
    env_vars: dict[str, str] = {}
    legacy = home / ".config/tailnet-renew.env"
    if legacy.is_file():
        env_vars.update(parse_env_file(legacy, allowed=ALLOWED_TAILNET_ENV))
    current = home / ".config/devbox/tailnet.env"
    if current.is_file():
        env_vars.update(parse_env_file(current, allowed=ALLOWED_TAILNET_ENV))
    return env_vars


def describe(info: dict) -> tuple[str, str]:
    """Return the level and the words for a report."""
    hours = info["hours_remaining"]
    if not info["online"]:
        state = {"not-installed": "not installed", "NeedsLogin": "signed out"}.get(info["backend_state"], "offline")
        return "FAIL", f"{state}. Run: tailscale status"
    if hours is None:
        return "ok", "online, the key does not expire"
    if hours < 24:
        return "warn", f"the key expires in {hours:.0f} h. Run: systemctl --user start tailnet-renew"
    return "ok", f"online, key valid for {hours:.0f} h"


def show_status(info: dict) -> None:
    level, detail = describe(info)
    show_row(level, "tailscale", detail)
    if info["dns_name"]:
        show_row("ok", "address", info["dns_name"].rstrip("."))
    if info["hours_remaining"] is None:
        return
    if info["renew_timer"]["active"] == "active":
        show_row("ok", "renewal", "the key is renewed automatically")
    else:
        show_row("warn", "renewal", "the key is not renewed automatically. Run: devbox tailnet install-renew")


def tailnet_status() -> dict:
    """Return Tailscale backend/expiry state and tailnet-renew systemd unit status."""
    home = Path.home()
    env_cfg = _read_tailnet_env(home)
    backend_state = "not-installed"
    online = False
    key_expiry: str | None = None
    hours_left: float | None = None
    dns_name = ""
    host_name = ""
    tailscale_ips: list[str] = []
    health: list[str] = []
    error = ""

    if shutil.which("tailscale"):
        proc = subprocess.run(
            ["tailscale", "status", "--json", "--peers=false"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
                backend_state = payload.get("BackendState", "Unknown")
                self_node = payload.get("Self") or {}
                online = backend_state == "Running" and self_node.get("Online") is True
                dns_name = self_node.get("DNSName", "")
                host_name = self_node.get("HostName", "")
                tailscale_ips = list(self_node.get("TailscaleIPs") or [])
                key_expiry = self_node.get("KeyExpiry")
                health = list(payload.get("Health") or [])
                hours_left = _parse_expiry_hours(key_expiry)
            except ValueError as exc:
                backend_state = "error"
                error = str(exc)
        else:
            backend_state = "unavailable"
            error = (proc.stderr or proc.stdout or "").strip()

    info = {
        "backend_state": backend_state,
        "online": online,
        "host_name": host_name,
        "dns_name": dns_name,
        "tailscale_ips": tailscale_ips,
        "key_expiry": key_expiry,
        "hours_left": hours_left,
        "hours_remaining": hours_left,
        "health": health,
        "account": env_cfg.get("TAILNET_ACCOUNT", ""),
        "login_server": env_cfg.get("TAILNET_LOGIN_SERVER", ""),
        "renew_service": _systemd_unit_state("tailnet-renew.service"),
        "renew_timer": _systemd_unit_state("tailnet-renew.timer"),
    }
    if error:
        info["error"] = error

    return info


def _validate_env_value(name: str, value: str) -> str:
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError(f"Invalid control character in {name}")
    return value


def install_oidc_renew(cfg: dict) -> Path:
    """Install tailnet OIDC renewal scripts, dependencies, data-only env, and systemd units."""
    home = Path.home()
    src_dir = ROOT / "assets/tailnet_oidc"
    install_dir = home / ".local/share/devbox/tailnet-oidc"
    install_dir.mkdir(parents=True, exist_ok=True)

    lock_dest = install_dir / "package-lock.json"
    prev_lock = lock_dest.read_bytes() if lock_dest.exists() else None
    for name in OIDC_FILES:
        src = src_dir / name
        if not src.is_file():
            raise RuntimeError(f"Missing tailnet OIDC asset: {src}")
        shutil.copy2(src, install_dir / name)

    needs_npm = not (install_dir / "node_modules/playwright-core").exists() or prev_lock != lock_dest.read_bytes()
    if needs_npm:
        npm_bin = shutil.which("npm")
        if not npm_bin:
            node_bin = _resolve_node(home)
            candidate = Path(node_bin).with_name("npm")
            if candidate.is_file():
                npm_bin = str(candidate)
        if not npm_bin:
            raise RuntimeError("npm not found; install base.node first")
        proc = subprocess.run(
            [npm_bin, "ci", "--omit=dev", "--no-audit", "--no-fund"],
            cwd=install_dir,
            check=False,
        )
        if proc.returncode:
            raise RuntimeError("npm ci failed for tailnet-oidc")

    network = cfg.get("network") or {}
    account = _validate_env_value("network.account", str(network.get("account") or "").strip())
    login_server = _validate_env_value("network.login_server", str(network.get("login_server") or "").strip())

    env_lines = ["# Data-only Tailscale OIDC renewal configuration; managed by devbox."]
    if account:
        env_lines.append(f"TAILNET_ACCOUNT={account}")
    if login_server:
        env_lines.append(f"TAILNET_LOGIN_SERVER={login_server}")
    managed_write(home / ".config/devbox/tailnet.env", ("\n".join(env_lines) + "\n").encode(), 0o600)

    node_bin = _resolve_node(home)
    service_template = (ROOT / "assets/systemd/tailnet-renew.service.in").read_text()
    service_unit = service_template.replace("@NODE@", node_bin)
    managed_write(home / ".config/systemd/user/tailnet-renew.service", service_unit.encode(), 0o644)

    timer_bytes = (ROOT / "assets/systemd/tailnet-renew.timer").read_bytes()
    managed_write(home / ".config/systemd/user/tailnet-renew.timer", timer_bytes, 0o644)

    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "tailnet-renew.timer")
    if (cfg.get("runtime") or {}).get("start_services"):
        run("systemctl", "--user", "start", "tailnet-renew.timer")
    return install_dir


def _tailnet_script_dir(home: Path) -> Path:
    install_dir = home / ".local/share/devbox/tailnet-oidc"
    if not install_dir.is_dir():
        raise RuntimeError("Tailnet OIDC scripts not installed; run 'devbox tailnet install-renew' first")
    return install_dir


def seed() -> int:
    """Seed the dedicated Brave automation profile from the everyday Brave Google session."""
    home = Path.home()
    install_dir = _tailnet_script_dir(home)
    script = install_dir / "seed.mjs"
    if not script.is_file():
        raise RuntimeError(f"Missing seed script: {script}")
    node_bin = _resolve_node(home)
    env = os.environ.copy()
    env.update(_read_tailnet_env(home))
    cmd = [node_bin, str(script)]
    if not env.get("DISPLAY") and shutil.which("xvfb-run"):
        cmd = ["xvfb-run", "-a", *cmd]
    proc = subprocess.run(cmd, cwd=install_dir, env=env, check=False)
    return proc.returncode


def renew(force: bool = False, account: str | None = None) -> int:
    """Run OIDC tailnet renewal via Brave under Xvfb."""
    home = Path.home()
    install_dir = _tailnet_script_dir(home)
    script = install_dir / "renew.mjs"
    if not script.is_file():
        raise RuntimeError(f"Missing renew script: {script}")
    node_bin = _resolve_node(home)
    xvfb_bin = shutil.which("xvfb-run")
    if not xvfb_bin:
        raise RuntimeError("xvfb-run not found; install xvfb first")
    env = os.environ.copy()
    env.update(_read_tailnet_env(home))
    if force:
        env["FORCE"] = "1"
    if account:
        env["TAILNET_ACCOUNT"] = _validate_env_value("account", account.strip())
    proc = subprocess.run([xvfb_bin, "-a", node_bin, str(script)], cwd=install_dir, env=env, check=False)
    return proc.returncode


def run_cli(argv: list[str] | None = None) -> int:
    """Dispatch ``devbox tailnet {status,seed,renew,install-renew}`` CLI commands."""
    parser = argparse.ArgumentParser(prog="devbox tailnet", description="Manage Tailscale status and OIDC renewal.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show tailnet status, key expiry, and renewal unit state")
    p_status.add_argument("--json", action="store_true")

    sub.add_parser("seed", help="Seed Brave OIDC automation profile")

    p_renew = sub.add_parser("renew", help="Run OIDC tailnet renewal")
    p_renew.add_argument("--force", action="store_true")
    p_renew.add_argument("--account", default=None)

    p_install = sub.add_parser("install-renew", help="Install OIDC renewal scripts, env, and systemd timer")
    p_install.add_argument("--profile", default=None)
    p_install.add_argument("--config", action="append", default=[])
    p_install.add_argument("--set", dest="overrides", action="append", default=[])

    ns = parser.parse_args(argv)
    if ns.command == "status":
        info = tailnet_status()
        if ns.json:
            print(json.dumps(info, indent=2))
        else:
            show_status(info)
        return 0
    if ns.command == "seed":
        return seed()
    if ns.command == "renew":
        return renew(force=ns.force, account=ns.account)
    if ns.command == "install-renew":
        cfg = load_config(profile=ns.profile, config_files=ns.config, overrides=ns.overrides)
        install_oidc_renew(cfg)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(run_cli())
