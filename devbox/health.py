"""Unified readiness gate (`devbox health`), machine status (`devbox status`), and diagnostics (`devbox doctor`)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from devbox import proxy, storage, tailnet
from devbox import run as run_mod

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


def _check_proxy(port: int | None = None) -> str:
    port = _configured_proxy_port() if port is None else port
    key = proxy._proxy_api_key()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/models",
        headers={"Authorization": "Bearer " + key},
    )
    opener = proxy.loopback_opener()
    with opener.open(req, timeout=3) as response:
        payload = json.load(response)
        models = payload.get("data", []) if isinstance(payload, dict) else []
    if not isinstance(models, list) or not models:
        raise RuntimeError("no models advertised")
    return f"authenticated proxy ready ({len(models)} models)"


def _check_units() -> str:
    for unit in ("cli-proxy-api", "t3code"):
        if _cmd("systemctl", "--user", "is-enabled", unit) != "enabled":
            raise RuntimeError(f"{unit} not enabled")
        _cmd("systemctl", "--user", "is-active", unit)
    if _cmd("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value") != "yes":
        raise RuntimeError("user lingering disabled")
    return "proxy + T3 enabled/active; user lingering enabled"


def _check_t3(port: int = DEFAULT_T3_PORT) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/", timeout=3) as response:
        if response.status != 200:
            raise RuntimeError("UI unavailable")
    return f"T3 UI HTTP 200 (:{port})"


def _check_tailnet() -> tuple[str, str | None]:
    _cmd("systemctl", "is-enabled", "tailscaled")
    data = json.loads(_cmd("tailscale", "status", "--json", "--peers=false"))
    if data.get("BackendState") != "Running" or not data.get("Self", {}).get("Online"):
        raise RuntimeError("Tailscale is offline")
    if data.get("Health"):
        raise RuntimeError("Tailscale reports health warnings; run tailscale status")
    warning = None
    expiry = data.get("Self", {}).get("KeyExpiry")
    if expiry and not expiry.startswith("0001-"):
        remaining = datetime.datetime.fromisoformat(expiry.replace("Z", "+00:00")) - datetime.datetime.now(
            datetime.timezone.utc
        )
        if remaining.total_seconds() < 7 * 86400:
            warning = f"node key expires {expiry}; renew or check tailnet-renew.service"
    return "Tailscale online", warning


def _check_power() -> str:
    if not run_mod.SLEEPLESS_CONF_DEST.exists():
        return "system power defaults (sleepless off)"
    text = _cmd("systemd-analyze", "cat-config", "systemd/logind.conf")
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    for key in ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked", "IdleAction"):
        if values.get(key) != "ignore":
            raise RuntimeError(f"{key} is not ignore")
    if os.environ.get("XDG_CURRENT_DESKTOP") or shutil.which("cinnamon"):
        for key in run_mod.GSETTINGS_KEYS:
            if (
                key[0] == "org.cinnamon.settings-daemon.plugins.power"
                and _cmd("/usr/bin/gsettings", "get", key[0], key[1]) != "'nothing'"
            ):
                raise RuntimeError(f"Cinnamon {key[1]} is not nothing")
    return "logind lid/idle sleep disabled"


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
    p = subprocess.run([t3_bin, "status"], capture_output=True, text=True, timeout=8, check=False)
    return (p.stdout or "").strip() or None


def _zswap_enabled() -> bool | None:
    p = Path("/sys/module/zswap/parameters/enabled")
    if not p.exists():
        return None
    try:
        return p.read_text().strip().upper() == "Y"
    except OSError:
        return None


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
            checks[name] = {"state": "fail", "detail": str(exc)}

    try:
        tailnet_info = tailnet.tailnet_status(as_json=True, emit=False)
        warn = None
        hours = tailnet_info.get("hours_remaining")
        if hours is not None and hours < 24:
            warn = f"key expires in {hours:.1f}h"
        checks["tailnet"] = {
            "state": "ok" if tailnet_info.get("online") else "fail",
            "detail": f"{tailnet_info.get('backend_state')} (expiry {tailnet_info.get('key_expiry') or 'none'})",
            "warning": warn,
            "data": tailnet_info,
        }
    except Exception as exc:
        checks["tailnet"] = {"state": "fail", "detail": str(exc)}

    try:
        storage_report = storage.check(storage.config())
    except Exception as exc:
        storage_report = {
            "warnings": [f"storage config/check error: {exc}"],
            "resources": {},
            "filesystems": [],
            "timeshift": {},
            "cleanup_enabled": False,
        }
    failed_units = _failed_user_units()
    return {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "checks": checks,
        "t3_status": _t3_status_text(),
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
    parser = argparse.ArgumentParser(prog="devbox health", description="Read-only readiness gate and health checks.")
    parser.add_argument("--proxy-ready", action="store_true")
    parser.add_argument("--wait", type=float, default=0)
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
                    if warn:
                        print(f"WARN {name}: {warn}", flush=True)
                    print(f"OK {name}: {detail}", flush=True)
            except Exception as exc:
                failed.append((name, fn, str(exc)))
                results[name] = {"state": "fail", "detail": str(exc)}
        if not failed:
            if args.json:
                print(json.dumps({"state": "ready", "checks": results}, indent=2))
            return 0
        if time.monotonic() >= deadline:
            if args.json:
                print(json.dumps({"state": "degraded", "checks": results}, indent=2))
            else:
                for name, _, err in failed:
                    print(f"FAIL {name}: {err}", file=sys.stderr)
            return 1
        pending = [(n, f) for n, f, _ in failed]
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    return 0


def status_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox status", description="Unified devbox readiness, storage, and timer status."
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--proxy-port", type=int, default=None)
    parser.add_argument("--t3-port", type=int, default=None)
    args = parser.parse_args(argv)

    summary = collect_status(proxy_port=args.proxy_port, t3_port=args.t3_port)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0 if summary["overall"] == "ready" else 1

    print(f"devbox status: {summary['overall'].upper()}")
    for name, info in summary["checks"].items():
        tag = "OK" if info["state"] == "ok" else "FAIL"
        print(f"  {tag:<4} {name:<10} {info['detail']}")
        if info.get("warning"):
            print(f"       WARN: {info['warning']}")
    if summary["failed_user_units"]:
        print("  FAIL failed-units: " + ", ".join(summary["failed_user_units"]))
    if summary["storage"]["warnings"]:
        print("  WARN storage: " + "; ".join(summary["storage"]["warnings"]))
    if summary["t3_status"]:
        print("--- t3 status ---")
        print(summary["t3_status"])
    return 0 if summary["overall"] == "ready" else 1


def doctor_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox doctor", description="Diagnose devbox issues and apply safe idempotent fixes."
    )
    parser.add_argument("--fix", action="store_true", help="apply safe idempotent recoveries (never deletes user data)")
    parser.add_argument("--t3", action="store_true", help="also delegate T3 repair to `t3 doctor` when --fix is set")
    parser.add_argument("--proxy-port", type=int, default=None)
    parser.add_argument("--t3-port", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    summary = collect_status(proxy_port=args.proxy_port, t3_port=args.t3_port)
    findings: list[dict[str, str]] = []
    actions: list[str] = []

    for name, info in summary["checks"].items():
        if info["state"] != "ok":
            findings.append({"area": name, "severity": "error", "message": info["detail"]})
        elif info.get("warning"):
            findings.append({"area": name, "severity": "warn", "message": info["warning"]})

    for unit in summary["failed_user_units"]:
        findings.append({"area": "systemd", "severity": "error", "message": f"failed user unit: {unit}"})

    for warn in summary["storage"]["warnings"]:
        findings.append({"area": "storage", "severity": "warn", "message": warn})

    if summary["zswap_enabled"] is False:
        findings.append({"area": "memory", "severity": "warn", "message": "zswap is disabled"})

    if args.fix:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        actions.append("systemctl --user daemon-reload")
        safe_recover = {"tailnet-renew.service", "agentic-health.service", "cpa-soonest-reset.service"}
        for unit in summary["failed_user_units"]:
            if unit in safe_recover:
                subprocess.run(["systemctl", "--user", "reset-failed", unit], check=False)
                subprocess.run(["systemctl", "--user", "start", "--no-block", unit], check=False)
                actions.append(f"restarted failed unit {unit}")
        if args.t3 and shutil.which("t3"):
            subprocess.run(["t3", "doctor"], check=False)
            actions.append("ran `t3 doctor`")

    payload = {"overall": summary["overall"], "findings": findings, "actions": actions}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"devbox doctor: {len(findings)} finding(s), {len(actions)} action(s)")
        for item in findings:
            print(f"  [{item['severity'].upper()}] {item['area']}: {item['message']}")
        for act in actions:
            print(f"  [FIX] {act}")
    return 0 if not any(f["severity"] == "error" for f in findings) else 1
