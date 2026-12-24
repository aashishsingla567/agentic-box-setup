#!/usr/bin/python3
"""Mount-safe startup, remote unlock, and resume orchestration. Standard library only."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

CONFIG_DIR = Path("/etc/agentic-startup")
STATE_DIR = Path("/var/lib/agentic-startup")
LIB = "/usr/local/libexec/devbox-startup.py"
INSTALLER_LIB = "/usr/local/libexec/devbox-startup-install.py"
REQUIRED = ("cli-proxy-api.service", "t3code.service")
OPTIONAL = (
    "agentic-proxy-ready.service",
    "agentic-health.timer",
    "tailnet-renew.timer",
    "dev-storage-check.timer",
    "dev-storage-audit.timer",
    "dev-storage-maintain.timer",
    "cli-proxy-api-update.timer",
    "cpa-soonest-reset.timer",
)
RECOVERABLE_UNITS = ("tailnet-renew.service", "agentic-health.service")
STOP = False


def run(argv, timeout=20, **kwargs):
    return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, **kwargs)


def atomic_json(path, value, mode=0o600):
    path = Path(path)
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, indent=2)
            out.write("\n")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load_config(user):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*[$]?", user):
        raise ValueError("Invalid account name")
    path = CONFIG_DIR / (user + ".json")
    st = path.stat()
    if st.st_uid != 0 or st.st_mode & 0o022 or path.is_symlink():
        raise ValueError("Startup configuration must be root-owned and not writable by others")
    cfg = json.loads(path.read_text())
    account = pwd.getpwnam(user)
    if account.pw_uid == 0 or cfg["uid"] != account.pw_uid or cfg["home"] != account.pw_dir:
        raise ValueError("Account identity changed; reinstall startup configuration")
    if cfg["user"] != user or not Path(cfg["home"]).is_absolute() or cfg["home"] in ("/", "/home"):
        raise ValueError("Invalid configured home")
    return cfg


def unescape_mount(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def mount_entries(text=None):
    if text is None:
        text = Path("/proc/self/mountinfo").read_text()
    entries = []
    for line in text.splitlines():
        before, after = line.split(" - ", 1)
        fields, fs = before.split(), after.split()
        entries.append(
            {
                "id": int(fields[0]),
                "device": fields[2],
                "root": unescape_mount(fields[3]),
                "target": unescape_mount(fields[4]),
                "options": fields[5].split(","),
                "fstype": fs[0],
                "source": unescape_mount(fs[1]),
            }
        )
    return entries


def inspect_home(cfg, entries=None, stat=os.stat, statvfs=os.statvfs):
    """Inspect mount metadata only; never read a potentially hidden user's files."""
    if cfg.get("home_policy", "ecryptfs") == "mounted":
        return inspect_mounted_home(cfg, entries, stat)
    try:
        home = stat(cfg["home"])
        candidates = [
            e
            for e in (mount_entries() if entries is None else entries)
            if e["target"] == cfg["home"] and e["device"] == f"{os.major(home.st_dev)}:{os.minor(home.st_dev)}"
        ]
        entry = candidates[-1] if candidates else None
        backing = stat(cfg["backing"])
        if entry and entry["fstype"] == "ecryptfs":
            allowed = {cfg["backing"], cfg["home"] + "/.Private"}
            if (
                entry["source"] in allowed
                and home.st_ino == backing.st_ino
                and home.st_dev != backing.st_dev
                and home.st_uid == cfg["uid"]
                and backing.st_uid == cfg["uid"]
                and "rw" in entry["options"]
            ):
                return {"state": "unlocked", "mount_id": entry["id"], "verified": True, "recovery": None}
            return {
                "state": "wrong-mount",
                "verified": False,
                "recovery": "findmnt, to see what is mounted on the home folder. Do not start anything before that",
            }
        # The template's root-private parent may be inaccessible to the user.
        # Its inode is recorded by the administrator; the backing filesystem
        # supplies the boot's device number (which need not stay stable).
        try:
            template_inode = stat(cfg["locked_home"]).st_ino
        except OSError:
            template_inode = cfg.get("locked_home_inode")
        protected = bool(
            entry
            and home.st_ino == template_inode
            and home.st_dev == backing.st_dev
            and statvfs(cfg["home"]).f_flag & os.ST_RDONLY
        )
        return {"state": "locked", "verified": False, "protected": protected, "recovery": "agentic-startup unlock"}
    except OSError:
        return {
            "state": "unavailable",
            "verified": False,
            "recovery": "findmnt, and check /etc/agentic-startup",
        }


def inspect_mounted_home(cfg, entries=None, stat=os.stat):
    """Require the enrolled block filesystem and home inode, including root-home layouts."""
    try:
        home = stat(cfg["home"])
        identity = cfg["mount_identity"]
        device = stat(identity["uuid_path"]).st_rdev
        entries = mount_entries() if entries is None else entries
        candidates = [
            e for e in entries if cfg["home"] == e["target"] or cfg["home"].startswith(e["target"].rstrip("/") + "/")
        ]
        # A nested unexpected mount must not be mistaken for the enrolled ancestor.
        entry = max(candidates, key=lambda e: (len(e["target"]), e["id"]), default=None)
        valid = bool(
            entry
            and all(entry[k] == identity[k] for k in ("target", "root", "fstype"))
            and entry["device"] == f"{os.major(device)}:{os.minor(device)}"
            and home.st_dev == device
            and home.st_ino == identity["home_inode"]
            and home.st_uid == cfg["uid"]
            and "rw" in entry["options"]
        )
        return {
            "state": "unlocked" if valid else "wrong-mount",
            "verified": valid,
            "mount_id": entry["id"] if entry and valid else None,
            "recovery": None if valid else "mount the right disk on the home folder",
        }
    except OSError:
        return {
            "state": "unavailable",
            "verified": False,
            "recovery": "unlock or mount the home disk, then agentic-startup start",
        }


def user_command(cfg, argv, timeout=25):
    env = {
        "HOME": cfg["home"],
        "USER": cfg["user"],
        "LOGNAME": cfg["user"],
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "XDG_RUNTIME_DIR": f"/run/user/{cfg['uid']}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{cfg['uid']}/bus",
    }
    if os.geteuid() == 0:
        return run(
            [
                "/usr/sbin/runuser",
                "-u",
                cfg["user"],
                "--",
                "/usr/bin/env",
                "-i",
                *[f"{k}={v}" for k, v in env.items()],
                *argv,
            ],
            timeout=timeout,
            cwd="/",
        )
    if os.getuid() != cfg["uid"]:
        raise PermissionError("This command must run as the configured account")
    return run(argv, timeout=timeout, env=env, cwd="/")


def userctl(cfg, *args):
    return user_command(cfg, ["/usr/bin/systemctl", "--user", *args])


def reconcile(cfg):
    if "workspace" not in cfg.get("components", ["workspace"]):
        return {"started": False, "reason": "workspace-not-configured"}
    state = inspect_home(cfg)
    if not state["verified"]:
        return {"started": False, "reason": state["state"]}
    if userctl(cfg, "daemon-reload").returncode:
        return {"started": False, "reason": "user-manager-unavailable"}
    # Recheck after reload before asking systemd to run any home-backed command.
    if not inspect_home(cfg)["verified"]:
        return {"started": False, "reason": "home-changed"}
    result = userctl(cfg, "--no-block", "start", "agentic-workspace.target")
    return {
        "started": result.returncode == 0,
        "reason": "queued" if result.returncode == 0 else "user-manager-unavailable",
    }


def stop_workspace(cfg):
    # Stop propagation belongs to PartOf= in the managed drop-ins.
    userctl(cfg, "stop", "agentic-workspace.target")


def prepare_locked(cfg):
    if os.geteuid() != 0:
        raise PermissionError("The locked-home guard requires root")
    state = inspect_home(cfg)
    if state["verified"] or state.get("protected"):
        return
    if cfg.get("home_policy") == "mounted":
        raise RuntimeError("Enrolled home filesystem is unavailable; no fallback is allowed")
    entries = [e for e in mount_entries() if e["target"] == cfg["home"]]
    if entries:
        raise RuntimeError("Refusing to cover an unexpected home mount")
    # This covers the legacy home, not the active eCryptfs mount. No old data is modified.
    result = run(["/usr/bin/mount", "--bind", cfg["locked_home"], cfg["home"]])
    if result.returncode:
        raise RuntimeError("Cannot install locked-home guard")
    result = run(["/usr/bin/mount", "-o", "remount,bind,ro,nosuid,nodev,noexec", cfg["home"]])
    if result.returncode:
        run(["/usr/bin/umount", cfg["home"]])
        raise RuntimeError("Cannot make locked-home guard read-only")
    if not inspect_home(cfg).get("protected"):
        raise RuntimeError("Locked-home guard verification failed")


# Every report uses these. They live here because this file also runs alone, as root.
COLORS = {"ok": 32, "warn": 33, "FAIL": 31}


def show_row(level: str, name: str, detail: str, file: TextIO | None = None) -> None:
    """Print one line of a report. A command to run gets its own line, where it is easy to copy."""
    screen = file or sys.stdout
    word = f"{level:<5}"
    if screen.isatty() and "NO_COLOR" not in os.environ:
        word = f"\033[{COLORS[level]}m{word}\033[0m"
    detail = detail.replace(". Run: ", "\n" + " " * 17 + "Run: ")
    print(f"{word} {name:<10} {detail}", file=screen, flush=True)


def show_report(rows: list[tuple[str, str, str]]) -> None:
    """Print the rows, and then whether the machine is ready."""
    for row in rows:
        show_row(*row)
    levels = [level for level, _, _ in rows]
    failed, warned = levels.count("FAIL"), levels.count("warn")
    if failed:
        print(f"\nNOT READY: {failed} failed, {warned} to look at")
    else:
        print(f"\nREADY, {warned} to look at" if warned else "\nREADY")


def loopback_opener() -> urllib.request.OpenerDirector:
    """Build an opener for local services that ignores proxies and refuses redirects.

    A redirect would carry the bearer token to wherever it points.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def http_status(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        # Credential probes stay on loopback, even with proxy/redirect settings.
        opener = loopback_opener() if headers else urllib.request.build_opener()
        with opener.open(request, timeout=3) as response:
            return response.status, response.read(1024 * 1024)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, b""
    except (OSError, ValueError):
        return None, b""


def proxy_probe(cfg):
    try:
        # Parse a single value, never source user-controlled shell code.
        key = None
        for line in (Path(cfg["home"]) / ".config/environment.d/cliproxy.conf").read_text().splitlines():
            if line.startswith("CLIPROXY_API_KEY="):
                key = line.split("=", 1)[1].strip().strip("\"'")
        if not key:
            return {"state": "missing-credential"}
        code, body = http_status(
            f"http://127.0.0.1:{cfg.get('proxy_port', 8317)}/v1/models",
            {"Authorization": "Bearer " + key},
        )
        payload = json.loads(body) if code == 200 else {}
        models = payload.get("data", []) if isinstance(payload, dict) else []
        if not isinstance(models, list):
            models = []
        return {"state": "ready" if models else "unavailable", "model_count": len(models)}
    except (OSError, ValueError, TypeError):
        return {"state": "unavailable"}


def tunnel_probe(cfg):
    """Probe only the T3-owned cloudflared loopback readiness endpoint."""
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != cfg["uid"] or (p / "comm").read_text().strip() != "cloudflared":
                continue
            if "/t3code.service" not in (p / "cgroup").read_text():
                continue
            args = (p / "cmdline").read_bytes().split(b"\0")
            value = args[args.index(b"--metrics") + 1].decode()
            if not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", value):
                continue
            addresses = [value]
            if value.endswith(":0"):
                inodes = set()
                for fd in (p / "fd").iterdir():
                    try:
                        link = str(fd.readlink())
                        if link.startswith("socket:["):
                            inodes.add(link[8:-1])
                    except OSError:
                        continue
                addresses = []
                for line in (p / "net/tcp").read_text().splitlines()[1:]:
                    fields = line.split()
                    if fields[3] == "0A" and fields[9] in inodes:
                        host, port = fields[1].split(":")
                        if host == "0100007F":
                            addresses.append("127.0.0.1:" + str(int(port, 16)))
            ready = any(http_status("http://" + address + "/ready")[0] == 200 for address in addresses)
            return {
                "state": "edge-connected" if ready else "unavailable",
                "external_authenticated_ui": "unverified",
            }
        except (OSError, ValueError, IndexError):
            continue
    return {"state": "unverified", "external_authenticated_ui": "unverified"}


def tailnet_probe():
    try:
        p = run(["/usr/bin/tailscale", "status", "--json"], timeout=5)
        data = json.loads(p.stdout)
        own = data.get("Self") or {}
        expiry = own.get("KeyExpiry")
        remaining = None
        if expiry and not expiry.startswith("0001-"):
            remaining = (
                dt.datetime.fromisoformat(expiry.replace("Z", "+00:00")) - dt.datetime.now(dt.timezone.utc)
            ).total_seconds() / 3600
        online = data.get("BackendState") == "Running" and own.get("Online") is True
        return {
            "state": "online" if online else "offline",
            "expires_at": expiry,
            "hours_remaining": round(remaining, 1) if remaining is not None else None,
            "expiry_warning": remaining is not None and remaining < 24,
            "health_warning": bool(data.get("Health")),
        }
    except (OSError, ValueError, subprocess.TimeoutExpired, TypeError):
        return {"state": "unverified"}


def checks(cfg):
    home = inspect_home(cfg)
    result = {
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "user": cfg["user"],
        "home": home,
        "tailnet": tailnet_probe(),
        "recovery": [],
    }
    if not home["verified"]:
        result.update(
            state="locked" if home["state"] == "locked" else "degraded",
            proxy={"state": "not-checked"},
            t3={"state": "not-checked"},
            remote={"state": "unverified", "external_authenticated_ui": "unverified"},
        )
        result["recovery"].append(home["recovery"])
        return result
    result["proxy"] = proxy_probe(cfg)
    code, _ = http_status(f"http://127.0.0.1:{cfg.get('t3_port', 3773)}/")
    result["t3"] = {"state": "ready" if code == 200 else "unavailable"}
    result["remote"] = tunnel_probe(cfg)
    try:
        code, _ = http_status(cfg["connectivity_url"]) if cfg.get("connectivity_url") else (None, b"")
        result["network"] = {"state": "reachable" if code is not None and code < 500 else "unverified"}
    except ValueError:
        result["network"] = {"state": "unverified"}
    local = result["proxy"]["state"] == result["t3"]["state"] == "ready"
    tailnet = result["tailnet"]
    remote = result["remote"]["state"] == "edge-connected"
    result["state"] = (
        "ready"
        if local
        and remote
        and tailnet["state"] == "online"
        and not tailnet.get("expiry_warning")
        and not tailnet.get("health_warning")
        and result["network"]["state"] == "reachable"
        else "degraded"
    )
    if not local:
        result["recovery"].append(
            "agentic-startup start. If that does not help: systemctl --user status cli-proxy-api t3code"
        )
        try:
            states = userctl(cfg, "show", *REQUIRED, "-p", "ActiveState", "--value").stdout.splitlines()
            if any(s == "activating" for s in states):
                result["state"] = "starting"
        except (OSError, subprocess.TimeoutExpired):
            pass
    if tailnet.get("expiry_warning"):
        result["recovery"].append(
            "systemctl --user start tailnet-renew. Once the key expires, you need to be at the machine or on its LAN"
        )
    if not remote:
        result["recovery"].append("t3 status, to see why T3 Connect is not connected")
    return result


def failed_user_units(cfg):
    """Return user systemd unit names currently in failed state."""
    try:
        p = userctl(cfg, "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager")
        if p.returncode != 0:
            return []
        units = []
        for line in p.stdout.splitlines():
            parts = line.split()
            if parts and parts[0].endswith((".service", ".timer", ".target")):
                units.append(parts[0])
        return units
    except (OSError, PermissionError, subprocess.SubprocessError):
        return []


def recover_failed_units(cfg, failed_units):
    """Reset and re-trigger safe failed oneshot units when online."""
    recovered = []
    for unit in failed_units:
        if unit not in RECOVERABLE_UNITS:
            continue
        try:
            reset = userctl(cfg, "reset-failed", unit)
            if reset.returncode == 0:
                started = userctl(cfg, "--no-block", "start", unit)
                if started.returncode == 0:
                    recovered.append(unit)
        except (OSError, PermissionError, subprocess.SubprocessError):
            continue
    return recovered


def t3_status_summary(cfg):
    """Return a bounded summary of `t3 status` when the `t3` CLI is installed."""
    t3_bin = shutil.which("t3")
    if not t3_bin:
        candidate = Path(cfg["home"]) / ".local/bin/t3"
        if candidate.is_file():
            t3_bin = str(candidate)
    if not t3_bin:
        return {"present": False}
    try:
        p = (
            user_command(cfg, [t3_bin, "status"], timeout=10)
            if os.geteuid() == 0
            else run([t3_bin, "status"], timeout=10)
        )
        lines = [line.strip() for line in (p.stdout or "").splitlines() if line.strip()]
        summary = " | ".join(lines[:5])[:300] if lines else ("ok" if p.returncode == 0 else "unavailable")
        return {"present": True, "ok": p.returncode == 0, "summary": summary}
    except (OSError, PermissionError, subprocess.SubprocessError):
        return {"present": True, "ok": False, "summary": "unavailable"}


# What each state of a part means. Any other state is a failure and is shown as it is.
WORKING = {
    "unlocked": "unlocked",
    "reachable": "online",
    "ready": "ready",
    "online": "online",
    "edge-connected": "T3 Connect is connected. Signing in from outside is not tested",
}
VERDICTS = {"ready": "READY", "starting": "STARTING. Look again in a minute", "locked": "LOCKED"}


def show_startup(result):
    """Print what is up, and what to do next."""
    for name in ("home", "network", "proxy", "t3", "tailnet", "remote"):
        part = result.get(name, {"state": "not-checked"})
        state = part["state"]
        level = "ok" if state in WORKING else "warn" if state == "not-checked" else "FAIL"
        detail = WORKING.get(state) or state.replace("-", " ").replace("unverified", "could not be checked")
        if state == "online" and part.get("hours_remaining") is not None:
            level = "warn" if part.get("expiry_warning") else level
            detail += f", key valid for {part['hours_remaining']:.0f} h"
        if state == "online" and part.get("health_warning"):
            level, detail = "warn", detail + ", but Tailscale reports a problem. Run: tailscale status"
        show_row(level, "tailscale" if name == "tailnet" else name, detail)
    for unit in result.get("failed_units", []):
        again = unit in result.get("recovered_units", [])
        show_row(
            "ok" if again else "FAIL", "services", unit + (" had failed and was started again" if again else " failed")
        )
    print("\n" + VERDICTS.get(result["state"], "NOT READY"))
    for step in result.get("recovery", []):
        print("Next: " + step)


def _emit_resume(result, as_json):
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        show_startup(result)


def resume(cfg, wait_seconds=45, recover_timers=True, as_json=False):
    """Unlock eCryptfs home if needed, reconcile workspace, wait for readiness, and recover timers."""
    home = inspect_home(cfg)
    unlocked_now = False
    if not home["verified"]:
        failure_reason = None
        failure_recovery = home.get("recovery") or "unlock the home folder, then devbox up"
        if cfg.get("home_policy", "ecryptfs") == "mounted":
            failure_reason = home.get("state", "unavailable")
            failure_recovery = "unlock or mount the home disk, then devbox up"
        elif os.geteuid() == 0:
            failure_reason = "root-cannot-unlock"
            failure_recovery = "run this again as your own user, without sudo"
        elif not sys.stdin.isatty():
            failure_reason = "tty-required"
            failure_recovery = "run devbox up in a terminal, because it asks for your password"
        else:
            unlock_proc = subprocess.run(["/usr/bin/ecryptfs-mount-private"], cwd="/", check=False)
            home = inspect_home(cfg)
            if unlock_proc.returncode != 0 or not home["verified"]:
                failure_reason = "unlock-failed"
                failure_recovery = "check the password, then devbox up. Nothing was started"
            else:
                unlocked_now = True
        if failure_reason is not None:
            result = {
                "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                "user": cfg["user"],
                "state": home.get("state", "locked"),
                "ready": False,
                "local_ready": False,
                "unlocked": False,
                "home": home,
                "reconcile": {"started": False, "reason": failure_reason},
                "proxy": {"state": "not-checked"},
                "t3": {"state": "not-checked"},
                "t3_status": {"present": False},
                "tailnet": tailnet_probe(),
                "remote": {"state": "unverified", "external_authenticated_ui": "unverified"},
                "network": {"state": "unverified"},
                "failed_units": [],
                "recovered_units": [],
                "recovery": [failure_recovery],
            }
            _emit_resume(result, as_json)
            return result

    rec = reconcile(cfg)
    workspace_enabled = "workspace" in cfg.get("components", ["workspace"])
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    status = checks(cfg)
    local_ready = status.get("proxy", {}).get("state") == "ready" and status.get("t3", {}).get("state") == "ready"

    while workspace_enabled and not local_ready:
        if not status.get("home", {}).get("verified"):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))
        if not rec.get("started") and rec.get("reason") == "user-manager-unavailable":
            rec = reconcile(cfg)
        status = checks(cfg)
        local_ready = status.get("proxy", {}).get("state") == "ready" and status.get("t3", {}).get("state") == "ready"

    failed_units = failed_user_units(cfg)
    online = status.get("network", {}).get("state") == "reachable" or status.get("tailnet", {}).get("state") == "online"
    recovered_units = recover_failed_units(cfg, failed_units) if (recover_timers and online and failed_units) else []
    remaining_failed = [u for u in failed_units if u not in recovered_units]
    t3_summary = t3_status_summary(cfg) if status.get("home", {}).get("verified") else {"present": False}

    recovery = list(status.get("recovery", []))
    if remaining_failed:
        recovery.append("systemctl --user status " + " ".join(remaining_failed))

    result = {
        "timestamp": status.get("timestamp", dt.datetime.now(dt.timezone.utc).isoformat()),
        "user": cfg["user"],
        "state": status["state"],
        "ready": status["state"] == "ready",
        "local_ready": local_ready,
        "unlocked": unlocked_now,
        "home": status["home"],
        "reconcile": rec,
        "proxy": status.get("proxy", {"state": "not-checked"}),
        "t3": status.get("t3", {"state": "not-checked"}),
        "t3_status": t3_summary,
        "tailnet": status.get("tailnet", {"state": "unverified"}),
        "remote": status.get("remote", {"state": "unverified", "external_authenticated_ui": "unverified"}),
        "network": status.get("network", {"state": "unverified"}),
        "failed_units": failed_units,
        "recovered_units": recovered_units,
        "recovery": recovery,
    }
    _emit_resume(result, as_json)
    return result


def configure_logging(cfg):
    folder = STATE_DIR / cfg["user"]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    logger = logging.getLogger("agentic-startup")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(folder / "startup.log", maxBytes=1024 * 1024, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    return logger, folder


class MountReconciler:
    """One state-machine tick, independent of the daemon loop for failure testing."""

    def __init__(self):
        self.identity = None
        self.manager = None
        self.reconciled = False
        self.retry_at = 0.0

    def tick(self, cfg, home, manager, now):
        identity = home.get("mount_id") if home["verified"] else None
        changed = (identity, manager) != (self.identity, self.manager)
        outcome = None
        if changed:
            if self.identity is not None and identity is None and "workspace" in cfg.get("components", ["workspace"]):
                stop_workspace(cfg)
                outcome = "home-unavailable; workspace-stopped"
            self.reconciled = False
            self.retry_at = 0.0
            self.identity, self.manager = identity, manager
        if (
            identity is not None
            and "workspace" in cfg.get("components", ["workspace"])
            and not self.reconciled
            and now >= self.retry_at
        ):
            result = reconcile(cfg)
            self.reconciled = result["started"]
            self.retry_at = now + 30
            outcome = result["reason"]
        return changed, outcome


def monitor(cfg):
    global STOP
    logger, folder = configure_logging(cfg)
    lock = os.open(folder / "monitor.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    signal.signal(signal.SIGTERM, lambda *_: set_stop())
    signal.signal(signal.SIGINT, lambda *_: set_stop())
    reconciler = MountReconciler()
    last_state = None
    last_check = -float("inf")
    try:
        while not STOP:
            home = inspect_home(cfg)
            manager = run(
                [
                    "/usr/bin/systemctl",
                    "show",
                    f"user@{cfg['uid']}.service",
                    "-p",
                    "InvocationID",
                    "--value",
                ]
            ).stdout.strip()
            now = time.monotonic()
            changed, outcome = reconciler.tick(cfg, home, manager, now)
            if changed:
                last_check = -float("inf")
            if outcome:
                logger.info("reconcile=%s", outcome)
            if now - last_check >= cfg.get("health_interval", 300) and "health" in cfg.get("components", ["health"]):
                # Credential-bearing probes run with the user's privileges, never as root.
                output = user_command(
                    cfg, ["/usr/bin/python3", LIB, "status", "--user", cfg["user"], "--json"], timeout=35
                )
                try:
                    state = json.loads(output.stdout)
                    if state["state"] not in ("locked", "starting", "ready", "degraded"):
                        raise ValueError()
                    atomic_json(folder / "latest-status.json", state)
                    if state["state"] != last_state:
                        logger.info("state=%s", state["state"])
                        last_state = state["state"]
                except (ValueError, KeyError):
                    logger.warning("status-probe-failed")
                last_check = now
            for _ in range(cfg.get("poll_interval", 15)):
                if STOP:
                    break
                time.sleep(1)
    finally:
        # systemd orders this service before the home mount on startup and reverses at shutdown.
        if (
            "workspace" in cfg.get("components", ["workspace"])
            and run(["/usr/bin/systemctl", "is-system-running"]).stdout.strip() == "stopping"
        ):
            stop_workspace(cfg)
        os.close(lock)


def set_stop():
    global STOP
    STOP = True


def run_cli(argv=None):
    parser = argparse.ArgumentParser(
        prog="devbox startup",
        description="Start the proxy and T3 after a reboot, once the home folder is there. "
        "`agentic-startup` is the same command, and also works while the home folder is locked.",
    )
    parser.add_argument(
        "command",
        choices=["status", "start", "unlock", "up", "check-home", "guard", "monitor", "uninstall"],
    )
    parser.add_argument("--user", default=pwd.getpwuid(os.getuid()).pw_name)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--wait", type=int, default=45)
    parser.add_argument("--no-recover", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config(args.user)
    if args.command in ("guard", "monitor", "uninstall") and os.geteuid() != 0:
        parser.error("This operation requires root")
    if args.command == "guard":
        prepare_locked(cfg)
        return 0
    if args.command == "monitor":
        monitor(cfg)
        return 0
    if args.command == "check-home":
        return 0 if inspect_home(cfg)["verified"] else 1
    if args.command == "uninstall":
        result = run(["/usr/bin/python3", INSTALLER_LIB, "--user", cfg["user"], "--uninstall"], timeout=120)
        print(result.stdout, end="")
        if result.returncode:
            print("Rollback stopped; inspect the private installer backup manifest.", file=sys.stderr)
        return result.returncode
    if args.command == "up":
        if os.geteuid() == 0:
            if not inspect_home(cfg)["verified"]:
                parser.error("Unlock must run as the configured user, without sudo")
            cmd = ["/usr/bin/python3", LIB, "up", "--user", cfg["user"], "--wait", str(args.wait)]
            if args.no_recover:
                cmd.append("--no-recover")
            if args.json:
                cmd.append("--json")
            result = user_command(cfg, cmd, timeout=max(35, args.wait + 20))
            print(result.stdout, end="")
            return result.returncode
        result = resume(cfg, wait_seconds=args.wait, recover_timers=not args.no_recover, as_json=args.json)
        if not result.get("home", {}).get("verified"):
            return 2
        if result.get("local_ready") or result.get("state") == "ready":
            return 0
        return 1
    if args.command == "unlock":
        if os.getuid() != cfg["uid"] or os.geteuid() == 0:
            parser.error("Unlock must run as the configured user, without sudo")
        if not inspect_home(cfg)["verified"]:
            if cfg.get("home_policy") == "mounted":
                print(
                    "Unlock or mount the home disk, then run: agentic-startup start",
                    file=sys.stderr,
                )
                return 2
            if not sys.stdin.isatty():
                parser.error("Run this in a terminal, because it asks for your password")
            # No capture: the distro helper owns private terminal password input.
            result = subprocess.run(["/usr/bin/ecryptfs-mount-private"], cwd="/", check=False)
            if result.returncode:
                print("The home folder is still locked, so nothing was started.", file=sys.stderr)
                return 2
    if args.command in ("start", "unlock"):
        result = reconcile(cfg)
        if args.json:
            print(json.dumps(result))
        elif result["started"]:
            print("Starting the proxy and T3.\nRun: devbox startup status")
        else:
            print("Nothing was started: " + result["reason"].replace("-", " ") + ".")
        return 0 if result["started"] else 2
    if os.geteuid() == 0:
        result = user_command(
            cfg,
            ["/usr/bin/python3", LIB, "status", "--user", cfg["user"], *(["--json"] if args.json else [])],
            timeout=35,
        )
        print(result.stdout, end="")
        return result.returncode
    state = checks(cfg)
    if args.json:
        print(json.dumps(state, indent=2))
    else:
        show_startup(state)
    return 0 if state["state"] == "ready" else 1


def main(argv=None):
    return run_cli(argv)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        # Never render subprocess output, response bodies, environment or exception details.
        print(
            "This failed. See /etc/agentic-startup and /var/lib/agentic-startup for the settings and logs.",
            file=sys.stderr,
        )
        sys.exit(2)
