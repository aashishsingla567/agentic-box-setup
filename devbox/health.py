"""Unified readiness gate (`devbox health`), machine status (`devbox status`), and diagnostics (`devbox doctor`)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from devbox import proxy, storage, tailnet
from devbox import run as run_mod
from devbox.startup import show_report, show_row

DEFAULT_T3_PORT = 3773
USER_TIMERS = (
    "agentic-health.timer",
    "tailnet-renew.timer",
    "cli-proxy-api-update.timer",
    "cpa-soonest-reset.timer",
    "dev-storage-check.timer",
    "dev-storage-audit.timer",
    "dev-storage-maintain.timer",
)


def _cmd(*args: str, timeout: int = 5) -> str:
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()


def _configured_proxy_port(home: Path | None = None) -> int:
    return proxy.configured_port(home)


def _configured_t3_port(home: Path | None = None) -> int:
    home = home or Path.home()
    dropin = home / ".config/systemd/user/t3code.service.d/provision.conf"
    if dropin.is_file():
        try:
            for line in dropin.read_text().splitlines():
                match = re.match(r"^\s*Environment=T3CODE_PORT=(\d+)\s*$", line)
                if match:
                    port = int(match.group(1))
                    if 1024 <= port <= 65535:
                        return port
        except OSError:
            pass
    env_val = os.environ.get("T3CODE_PORT", "").strip()
    if env_val.isdigit():
        port = int(env_val)
        if 1024 <= port <= 65535:
            return port
    return DEFAULT_T3_PORT


def _fetch(opener: urllib.request.OpenerDirector, request: urllib.request.Request, port: int, unit: str) -> bytes:
    try:
        with opener.open(request, timeout=3) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        error.close()
        problem = f"answers with error {error.code} on port {port}"
    except OSError:
        problem = f"does not answer on port {port}"
    raise RuntimeError(f"{problem}. Run: systemctl --user restart {unit}")


def _check_proxy(port: int | None = None) -> str:
    port = _configured_proxy_port() if port is None else port
    key = proxy._proxy_api_key()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/models",
        headers={"Authorization": "Bearer " + key},
    )
    payload = json.loads(_fetch(proxy.loopback_opener(), req, port, "cli-proxy-api"))
    models = payload.get("data", []) if isinstance(payload, dict) else []
    if not isinstance(models, list) or not models:
        raise RuntimeError("offers no models. Run: systemctl --user restart cli-proxy-api")
    return f"ready, {len(models)} models"


def _answer(*args: str) -> str:
    """Return what a command prints, even if it reports a problem with its exit code."""
    return subprocess.run(args, capture_output=True, text=True, timeout=5, check=False).stdout.strip()


def _check_units() -> str:
    for unit in ("cli-proxy-api", "t3code"):
        if _answer("systemctl", "--user", "is-enabled", unit) != "enabled":
            raise RuntimeError(f"{unit} does not start by itself. Run: systemctl --user enable --now {unit}")
        if _answer("systemctl", "--user", "is-active", unit) != "active":
            raise RuntimeError(f"{unit} is not running. Run: systemctl --user restart {unit}")
    if _answer("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value") != "yes":
        raise RuntimeError("nothing starts until you sign in. Run: loginctl enable-linger")
    return "the proxy and T3 run, and start by themselves"


def _check_t3(port: int = DEFAULT_T3_PORT) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    _fetch(opener, urllib.request.Request(f"http://127.0.0.1:{port}/"), port, "t3code")
    return f"answers on port {port}"


def _check_tailnet() -> tuple[str, str | None]:
    if _answer("systemctl", "is-enabled", "tailscaled") != "enabled":
        raise RuntimeError("does not start by itself. Run: sudo systemctl enable --now tailscaled")
    info = tailnet.tailnet_status()
    level, detail = tailnet.describe(info)
    if level == "FAIL":
        raise RuntimeError(detail)
    if info["health"]:
        raise RuntimeError("Tailscale reports a problem. Run: tailscale status")
    return ("online", detail) if level == "warn" else (detail, None)


def _check_power() -> str:
    if not run_mod.SLEEPLESS_CONF_DEST.exists():
        return "uses the normal sleep settings"
    text = _cmd("systemd-analyze", "cat-config", "systemd/logind.conf")
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    for key in ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked", "IdleAction"):
        if values.get(key) != "ignore":
            raise RuntimeError(f"may sleep, because {key} is not `ignore`. Run: devbox awake --on")
    if os.environ.get("XDG_CURRENT_DESKTOP") or shutil.which("cinnamon"):
        for key in run_mod.GSETTINGS_KEYS:
            if (
                key[0] == "org.cinnamon.settings-daemon.plugins.power"
                and _cmd("/usr/bin/gsettings", "get", key[0], key[1]) != "'nothing'"
            ):
                raise RuntimeError(f"may sleep, because the desktop's {key[1]} is set. Run: devbox awake --on")
    return "stays awake, also with the lid closed"


# `devbox doctor --fix` may start these again, because running them twice does no harm.
RECOVERABLE = {"tailnet-renew.service", "agentic-health.service", "cpa-soonest-reset.service"}
MANAGED_USER_SERVICES = {
    "cli-proxy-api.service",
    "cli-proxy-api-update.service",
    "cpa-soonest-reset.service",
    "t3code.service",
    "tailnet-renew.service",
    "agentic-health.service",
    "dev-storage-check.service",
    "dev-storage-audit.service",
    "dev-storage-maintain.service",
}


def _failed_user_units() -> list[str]:
    p = subprocess.run(
        ["systemctl", "--user", "--failed", "--type=service", "--plain", "--no-legend", "--no-pager"],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        return []
    units = []
    for line in p.stdout.splitlines():
        if not line.strip():
            continue
        name = line.split()[0]
        if name in MANAGED_USER_SERVICES:
            units.append(name)
    return units


def _timer_states() -> dict[str, dict[str, str]]:
    states: dict[str, dict[str, str]] = {}
    for unit in USER_TIMERS:
        p = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                unit,
                "-p",
                "LoadState",
                "-p",
                "ActiveState",
                "-p",
                "UnitFileState",
                "--value",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        lines = p.stdout.splitlines() if p.returncode == 0 else []
        if len(lines) >= 3 and lines[0] == "loaded":
            states[unit] = {"active": lines[1], "enabled": lines[2]}
    return states


def _t3_status_text() -> str | None:
    t3_bin = shutil.which("t3")
    if not t3_bin:
        return None
    try:
        p = subprocess.run([t3_bin, "status"], capture_output=True, text=True, timeout=8, check=False)
    except subprocess.TimeoutExpired:
        return None
    return (p.stdout or "").strip() or None


def _zswap_enabled() -> bool | None:
    p = Path("/sys/module/zswap/parameters/enabled")
    if not p.exists():
        return None
    try:
        return p.read_text().strip().upper() == "Y"
    except OSError:
        return None


def _reason(error: Exception) -> str:
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        return f"could not be checked. Run: {shlex.join(error.cmd)}"
    if isinstance(error, FileNotFoundError):
        return f"could not be checked, because {error.filename} is missing"
    return str(error)


def collect_status(proxy_port: int | None = None, t3_port: int | None = None) -> dict:
    """Gather unified machine health across startup, tailnet, proxy, T3, storage, and timers."""
    proxy_port = _configured_proxy_port() if proxy_port is None else proxy_port
    t3_port = _configured_t3_port() if t3_port is None else t3_port
    checks: dict[str, dict] = {}
    for name, fn in (
        ("proxy", lambda: _check_proxy(proxy_port)),
        ("services", _check_units),
        ("t3", lambda: _check_t3(t3_port)),
        ("power", _check_power),
    ):
        try:
            checks[name] = {"state": "ok", "detail": fn()}
        except Exception as exc:
            checks[name] = {"state": "fail", "detail": _reason(exc)}

    try:
        tailnet_info = tailnet.tailnet_status()
        level, detail = tailnet.describe(tailnet_info)
        checks["tailnet"] = {
            "state": "fail" if level == "FAIL" else "ok",
            "detail": detail,
            "warning": detail if level == "warn" else None,
            "data": tailnet_info,
        }
    except Exception as exc:
        checks["tailnet"] = {"state": "fail", "detail": _reason(exc)}

    try:
        storage_report = storage.check(storage.config())
    except Exception as exc:
        storage_report = {
            "warnings": [f"disk use could not be checked: {_reason(exc)}"],
            "resources": {},
            "filesystems": [],
            "timeshift": {},
            "cleanup_enabled": False,
        }
    failed_units = _failed_user_units()
    return {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "checks": checks,
        "zswap_enabled": _zswap_enabled(),
        "failed_user_units": failed_units,
        "timers": _timer_states(),
        "storage": {
            "warnings": storage_report.get("warnings", []),
            "resources": storage_report.get("resources", {}),
            "filesystems": storage_report.get("filesystems", []),
            "timeshift": storage_report.get("timeshift", {}),
            "cleanup_enabled": storage_report.get("cleanup_enabled", False),
        },
        "overall": (
            "ready"
            if all(checks[k]["state"] == "ok" for k in ("proxy", "services", "t3", "tailnet")) and not failed_units
            else "degraded"
        ),
    }


def health_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox health", description="Check the proxy, T3 and Tailscale. Services wait for this at startup."
    )
    parser.add_argument("--proxy-ready", action="store_true", help="check only the proxy")
    parser.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="keep trying for this long")
    parser.add_argument("--proxy-port", type=int, default=None)
    parser.add_argument("--t3-port", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    proxy_port = _configured_proxy_port() if args.proxy_port is None else args.proxy_port
    t3_port = _configured_t3_port() if args.t3_port is None else args.t3_port

    def build_pending():
        items = [("proxy", lambda: _check_proxy(proxy_port))]
        if args.proxy_ready:
            return items
        return [
            *items,
            ("services", _check_units),
            ("t3", lambda: _check_t3(t3_port)),
            ("tailscale", lambda: _check_tailnet()),
            ("power", _check_power),
        ]

    deadline = time.monotonic() + args.wait
    pending = build_pending()
    results: dict[str, dict] = {}
    while pending:
        failed = []
        for name, fn in pending:
            try:
                out = fn()
                if isinstance(out, tuple):
                    detail, warn = out
                else:
                    detail, warn = out, None
                results[name] = {"state": "ok", "detail": detail, "warning": warn}
                if not args.json:
                    show_row("warn" if warn else "ok", name, warn or detail)
            except Exception as exc:
                failed.append((name, fn, _reason(exc)))
                results[name] = {"state": "fail", "detail": _reason(exc)}
        if not failed:
            if args.json:
                print(json.dumps({"state": "ready", "checks": results}, indent=2))
            return 0
        if time.monotonic() >= deadline:
            if args.json:
                print(json.dumps({"state": "degraded", "checks": results}, indent=2))
            else:
                for name, _, err in failed:
                    show_row("FAIL", name, err, file=sys.stderr)
            return 1
        pending = [(n, f) for n, f, _ in failed]
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return 0


def _problems(summary: dict) -> list[tuple[str, str, str]]:
    """List what is not part of a check: failed services, and what the machine is short of."""
    rows = []
    for unit in summary["failed_user_units"]:
        fix = "devbox doctor --fix" if unit in RECOVERABLE else f"journalctl --user -u {unit} -n 50"
        rows.append(("FAIL", "services", f"{unit} failed. Run: {fix}"))
    rows += [("warn", "machine", warning) for warning in summary["storage"]["warnings"]]
    if summary["zswap_enabled"] is False:
        rows.append(("warn", "machine", "zswap is off, so running out of memory is slower"))
    return rows


def _check_row(name: str, check: dict) -> tuple[str, str, str]:
    name = "tailscale" if name == "tailnet" else name
    if check["state"] != "ok":
        return "FAIL", name, check["detail"]
    if check.get("warning"):
        return "warn", name, check["warning"]
    return "ok", name, check["detail"]


def status_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox status", description="Show whether everything runs, and how to fix what does not."
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--proxy-port", type=int, default=None)
    parser.add_argument("--t3-port", type=int, default=None)
    args = parser.parse_args(argv)

    summary = collect_status(proxy_port=args.proxy_port, t3_port=args.t3_port)
    if args.json:
        print(json.dumps(summary | {"t3_status": _t3_status_text()}, indent=2))
        return 0 if summary["overall"] == "ready" else 1

    rows = [_check_row(name, check) for name, check in summary["checks"].items()]
    rows += storage.space_row(summary["storage"]["filesystems"])
    show_report(rows + _problems(summary))
    return 0 if summary["overall"] == "ready" else 1


def doctor_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox doctor", description="Show only what is wrong, and fix what is safe to fix."
    )
    parser.add_argument(
        "--fix", action="store_true", help="start failed services again where that is safe; deletes nothing"
    )
    parser.add_argument("--t3", action="store_true", help="with --fix, also run `t3 doctor`")
    parser.add_argument("--proxy-port", type=int, default=None)
    parser.add_argument("--t3-port", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    summary = collect_status(proxy_port=args.proxy_port, t3_port=args.t3_port)
    rows = [row for row in (_check_row(name, check) for name, check in summary["checks"].items()) if row[0] != "ok"]
    rows += _problems(summary)
    actions: list[str] = []

    if args.fix:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        actions.append("reloaded the service files")
        for unit in summary["failed_user_units"]:
            if unit in RECOVERABLE:
                subprocess.run(["systemctl", "--user", "reset-failed", unit], check=False)
                subprocess.run(["systemctl", "--user", "start", "--no-block", unit], check=False)
                actions.append(f"started {unit} again")
        if args.t3 and shutil.which("t3"):
            subprocess.run(["t3", "doctor"], check=False)
            actions.append("ran `t3 doctor`")

    if args.json:
        severity = {"FAIL": "error", "warn": "warn"}
        findings = [{"area": area, "severity": severity[level], "message": message} for level, area, message in rows]
        print(json.dumps({"overall": summary["overall"], "findings": findings, "actions": actions}, indent=2))
    elif rows:
        show_report(rows)
    else:
        print("Nothing is wrong.")
    if actions and not args.json:
        print("\nDone: " + ", ".join(actions))
    return 1 if any(level == "FAIL" for level, _, _ in rows) else 0
