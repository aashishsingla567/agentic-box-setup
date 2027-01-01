"""Unified proxy provisioning, readiness, updater, account ranker, and agy launcher."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from pathlib import Path

from devbox.config import ROOT, checked_release, managed_write, run, safe_tar
from devbox.startup import loopback_opener, show_row

DEFAULT_REPO = "router-for-me/CLIProxyAPI"
DEFAULT_PORT = 8317
DEFAULT_MANAGEMENT_BASE = "http://127.0.0.1:8317/v0/management"
DEFAULT_MIN_CLAUDE_UA = "2.1.290"
DEFAULT_SMOKE_MODEL = "claude-haiku-5-5"

WEEK = 7 * 24 * 3600
MAX_AHEAD = 8 * 24 * 3600  # guards the overage trap: monthly resets are ignored
EXHAUSTED_UTIL = 0.995

H_RESET_7D = "Anthropic-Ratelimit-Unified-7d-Reset"
H_UTIL_7D = "Anthropic-Ratelimit-Unified-7d-Utilization"
H_STATUS_7D = "Anthropic-Ratelimit-Unified-7d-Status"
H_RESET_5H = "Anthropic-Ratelimit-Unified-5h-Reset"
H_STATUS_5H = "Anthropic-Ratelimit-Unified-5h-Status"

CLASS_PROBE, CLASS_ACTIVE, CLASS_PAUSED, CLASS_EXHAUSTED = 0, 1, 2, 3
CLASS_NAMES = {
    CLASS_PROBE: "unknown",
    CLASS_ACTIVE: "active",
    CLASS_PAUSED: "paused",
    CLASS_EXHAUSTED: "exhausted",
}

AGY_GATEWAY_MODELS = ",".join(
    [
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
        "gemini-3.1-flash-lite",
        "gemini-3-flash",
    ]
)


def _proxy_api_key(home: Path | None = None) -> str:
    home = home or Path.home()
    env_file = home / ".config/environment.d/cliproxy.conf"
    if not env_file.exists():
        return ""
    values = [
        line.partition("=")[2].strip().strip("\"'")
        for line in env_file.read_text().splitlines()
        if line.startswith("CLIPROXY_API_KEY=")
    ]
    if len(values) != 1 or not values[0]:
        return ""
    return values[0]


def configured_port(home: Path | None = None) -> int:
    """Return configured CLIProxyAPI loopback port from config.yaml, or DEFAULT_PORT."""
    home = home or Path.home()
    config_file = home / ".config/cli-proxy-api/config.yaml"
    if not config_file.is_file():
        return DEFAULT_PORT
    try:
        text = config_file.read_text()
    except OSError:
        return DEFAULT_PORT
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    if isinstance(doc, dict):
        port = doc.get("port")
        if type(port) is int and 1024 <= port <= 65535:
            return port
    for line in text.splitlines():
        match = re.match(r"^\s*port\s*:\s*(\d+)\s*(?:#.*)?$", line)
        if match:
            port = int(match.group(1))
            if 1024 <= port <= 65535:
                return port
    return DEFAULT_PORT


def ready(port: int | None = None) -> bool:
    """Return True if the local proxy answers /v1/models with valid authenticated JSON."""
    port = configured_port() if port is None else port
    try:
        key = _proxy_api_key()
        if not key:
            return False
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models",
            headers={"Authorization": "Bearer " + key},
        )
        opener = loopback_opener()
        with opener.open(req, timeout=3) as response:
            payload = json.loads(response.read(1024 * 1024))
            return response.status == 200 and isinstance(payload, dict) and isinstance(payload.get("data"), list)
    except urllib.error.HTTPError as error:
        error.close()
        return False
    except (OSError, ValueError):
        return False


def proxy_ready(port: int | None = None, wait: int = 0) -> bool:
    """Check proxy readiness once or poll until timeout."""
    port = configured_port() if port is None else port
    if wait <= 0:
        return ready(port)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if ready(port):
            return True
        time.sleep(2)
    return False


def _arch_slug() -> str:
    machine = platform.machine()
    mapping = {"x86_64": "amd64", "aarch64": "aarch64", "arm64": "aarch64"}
    if machine not in mapping:
        raise RuntimeError(f"Unsupported architecture for CLIProxyAPI: {machine}")
    return mapping[machine]


def install_proxy(cfg: dict) -> None:
    """Install the pinned CLIProxyAPI release after verifying its SHA-256 digest."""
    version = cfg["runtime"]["proxy_version"]
    arch = _arch_slug()
    binary = Path.home() / ".local/bin/cli-proxy-api"
    version_file = binary.with_name("cli-proxy-api.agentic-version")
    updated_marker = binary.with_name("cli-proxy-api.agentic-updated")
    if binary.exists():
        if not version_file.exists():
            raise RuntimeError(
                "Existing proxy binary preserved; select configure/verify or manage its upgrade explicitly"
            )
        installed = version_file.read_text().strip()
        if installed == version:
            return
        if (
            installed
            and (cfg["runtime"].get("proxy_auto_update") or updated_marker.exists())
            and version_ge(installed, version)
        ):
            print(f"Preserving managed updated proxy {installed} (>= pinned {version})")
            return
        raise RuntimeError("Existing proxy binary preserved; select configure/verify or manage its upgrade explicitly")
    with tempfile.TemporaryDirectory(prefix="agentic-proxy-") as tmp:
        archive = Path(tmp) / "release.tar.gz"
        checked_release(DEFAULT_REPO, version, f"CLIProxyAPI_{version}_linux_{arch}.tar.gz", archive)
        unpack = Path(tmp) / "unpack"
        unpack.mkdir()
        safe_tar(archive, unpack)
        matches = list(unpack.rglob("cli-proxy-api"))
        if len(matches) != 1:
            raise RuntimeError("Unexpected proxy release contents")
        binary.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(matches[0], binary)
        binary.chmod(0o755)
        version_file.write_text(version + "\n")
        updated_marker.unlink(missing_ok=True)


def _install_unit_asset(name: str, enable: bool = True, start: bool = False) -> None:
    src = ROOT / "assets/systemd" / name
    dest = Path.home() / ".config/systemd/user" / name
    managed_write(dest, src.read_bytes(), 0o644)
    if enable:
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", name)
        if start:
            run("systemctl", "--user", "start", name)


def install_agy_launcher(home: Path | None = None) -> Path:
    """Install the agy gateway wrapper while preserving the official ELF binary."""
    home = home or Path.home()
    bin_path = home / ".local/bin/agy"
    libexec = home / ".local/libexec/antigravity/agy"
    if bin_path.is_symlink():
        raise RuntimeError("Managed file cannot be a symlink")
    if bin_path.exists():
        head = bin_path.read_bytes()[:4]
        if head == b"\x7fELF":
            libexec.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(bin_path), str(libexec))
        else:
            stamp = bin_path.with_name(bin_path.name + ".agentic-sha256")
            text = bin_path.read_text(errors="replace")
            if "# agentic-stack: agy-cliproxy-launcher" in text and not stamp.exists():
                bin_path.unlink()
            elif not stamp.exists():
                raise RuntimeError("Unrecognized agy launcher; refusing to replace it.")
    if not libexec.exists() or not os.access(libexec, os.X_OK):
        raise RuntimeError("Missing official AGY executable")
    wrapper = (
        "#!/bin/sh\n"
        "# agentic-stack: agy-cliproxy-launcher\n"
        'if [ -x "$HOME/.local/bin/devbox" ]; then exec "$HOME/.local/bin/devbox" proxy agy "$@"; fi\n'
        f'exec /usr/bin/python3 "{ROOT / "bin/devbox"}" proxy agy "$@"\n'
    )
    managed_write(bin_path, wrapper.encode(), 0o755)
    return bin_path


def configure_proxy(cfg: dict) -> None:
    """Configure loopback CLIProxyAPI, credential file, user unit, and optional timers."""
    home = Path.home()
    env = home / ".config/environment.d/cliproxy.conf"
    if (home / ".config/cli-proxy-api/config.yaml").exists() and not env.exists():
        raise RuntimeError(
            "Existing proxy configuration has no managed credential source; "
            "preserve its credentials and configure it manually"
        )
    if env.exists():
        keys = [
            line.split("=", 1)[1].strip().strip("\"'")
            for line in env.read_text().splitlines()
            if line.startswith("CLIPROXY_API_KEY=")
        ]
        if len(keys) != 1 or not keys[0]:
            raise RuntimeError("Existing proxy credential source is incomplete")
        key = keys[0]
    else:
        key = secrets.token_urlsafe(32)
        managed_write(env, ("CLIPROXY_API_KEY=" + key + "\n").encode())
    auth = home / ".config/cli-proxy-api/auths"
    auth.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth.chmod(0o700)
    strategy = "fill-first" if cfg["runtime"].get("proxy_rank_accounts") else "round-robin"
    settings: dict = {
        "host": "127.0.0.1",
        "port": cfg["runtime"]["proxy_port"],
        "auth-dir": str(auth),
        "api-keys": [key],
        "usage-statistics-enabled": True,
        "routing": {"strategy": strategy},
    }
    config_path = home / ".config/cli-proxy-api/config.yaml"
    if cfg["runtime"].get("proxy_rank_accounts"):
        mgmt_secret_path = home / ".config/cli-proxy-api/management-secret.txt"
        if mgmt_secret_path.is_symlink():
            raise RuntimeError("Managed file cannot be a symlink")
        if mgmt_secret_path.exists():
            mgmt_secret = mgmt_secret_path.read_text().strip()
            if not mgmt_secret:
                raise RuntimeError("Existing proxy management secret is empty")
        else:
            mgmt_secret = secrets.token_urlsafe(32)
            managed_write(mgmt_secret_path, (mgmt_secret + "\n").encode(), 0o600)
        settings["management"] = {"allow-remote": False, "secret-key": mgmt_secret}

        # CLIProxyAPI hashes plaintext management.secret-key to bcrypt in config.yaml on startup.
        config_unchanged = False
        stamp = config_path.with_name(config_path.name + ".agentic-sha256")
        if config_path.is_file() and not config_path.is_symlink() and stamp.is_file():
            try:
                existing_bytes = config_path.read_bytes()
                existing_doc = json.loads(existing_bytes)
            except (OSError, ValueError):
                existing_bytes, existing_doc = b"", None
            if (
                isinstance(existing_doc, dict)
                and existing_doc.get("api-keys") == [key]
                and isinstance(existing_doc.get("management"), dict)
                and isinstance(existing_doc["management"].get("secret-key"), str)
                and re.match(r"^\$2[aby]\$\d{2}\$", existing_doc["management"]["secret-key"])
            ):
                settings["management"]["secret-key"] = existing_doc["management"]["secret-key"]
                if existing_doc == settings:
                    config_unchanged = True
                else:
                    stamp.write_text(hashlib.sha256(existing_bytes).hexdigest() + "\n")

    else:
        config_unchanged = False

    if not config_unchanged:
        # JSON is a YAML subset; keeping a managed subset avoids rewriting unknown YAML.
        managed_write(config_path, (json.dumps(settings, indent=2) + "\n").encode())
    unit = (
        "[Unit]\n"
        "Description=CLIProxyAPI local provider gateway\n"
        "StartLimitIntervalSec=0\n"
        "[Service]\n"
        "ExecStart=%h/.local/bin/cli-proxy-api -config %h/.config/cli-proxy-api/config.yaml\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    managed_write(home / ".config/systemd/user/cli-proxy-api.service", unit.encode(), 0o644)
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "cli-proxy-api.service")
    start_services = bool(cfg["runtime"]["start_services"])
    if start_services:
        run("systemctl", "--user", "start", "cli-proxy-api.service")
    if cfg["runtime"].get("proxy_auto_update"):
        _install_unit_asset("cli-proxy-api-update.service", enable=False)
        _install_unit_asset("cli-proxy-api-update.timer", enable=True, start=start_services)
    if cfg["runtime"].get("proxy_rank_accounts"):
        _install_unit_asset("cpa-soonest-reset.service", enable=False)
        _install_unit_asset("cpa-soonest-reset.timer", enable=True, start=start_services)
    if cfg["runtime"].get("agy_launcher"):
        install_agy_launcher(home)
    print("The proxy is set up, for this machine only. Now sign in to your model accounts.")


def configure_t3_dependencies(cfg: dict) -> None:
    """Write T3's proxy-readiness gate unit and optional systemd resource drop-in."""
    home = Path.home()
    proxy_port = cfg["runtime"]["proxy_port"]
    gate = (
        "[Unit]\n"
        "Description=Authenticated local proxy readiness\n"
        "Requires=cli-proxy-api.service\n"
        "After=cli-proxy-api.service\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        "TimeoutStartSec=130\n"
        f"ExecStart=%h/.local/bin/devbox proxy ready --port {proxy_port} --wait 120\n"
    )
    managed_write(home / ".config/systemd/user/agentic-proxy-ready.service", gate.encode(), 0o644)
    values = cfg["runtime"]["limits"]
    rows = []
    for key, unit_key, suffix in [
        ("memory_high_gib", "MemoryHigh", "G"),
        ("memory_max_gib", "MemoryMax", "G"),
        ("tasks_max", "TasksMax", ""),
        ("cpu_quota_percent", "CPUQuota", "%"),
    ]:
        if values[key]:
            rows.append(f"{unit_key}={values[key]}{suffix}")
    # Empty/zero overrides leave native T3 and existing administrator limits in effect.
    managed_write(
        home / ".config/systemd/user/t3code.service.d/resources.conf",
        ("[Service]\n" + "\n".join(rows) + "\n").encode(),
        0o644,
    )


def configure_t3(cfg: dict) -> None:
    """Configure T3 systemd drop-ins without restarting an already installed T3 service."""
    if not shutil.which("t3"):
        raise RuntimeError("Install dev-tools.t3code first")
    home = Path.home()
    unit = home / ".config/systemd/user/t3code.service"
    port = cfg["runtime"]["t3_port"]
    # Service installation is the supported T3 launcher path; never invent its ExecStart.
    if not unit.exists() and not cfg["runtime"]["start_services"]:
        raise RuntimeError(
            "Missing T3 service: its supported installer starts it. "
            "Set runtime.start_services=true explicitly, or install it yourself first."
        )
    configure_t3_dependencies(cfg)
    dropin = (
        "[Unit]\n"
        "Requires=agentic-proxy-ready.service\n"
        "After=agentic-proxy-ready.service\n"
        "[Service]\n"
        "EnvironmentFile=-%h/.config/environment.d/cliproxy.conf\n"
        f"Environment=T3CODE_PORT={port}\n"
        "Environment=PATH=%h/.local/share/agentic-box/node/current/bin:%h/.local/bin:%h/.opencode/bin:"
        "/usr/local/bin:/usr/bin:/bin\n"
    )
    managed_write(home / ".config/systemd/user/t3code.service.d/provision.conf", dropin.encode(), 0o644)
    if not unit.exists():
        env = os.environ.copy()
        env["T3CODE_PORT"] = str(port)
        proc = subprocess.run(["t3", "service", "install"], env=env, check=False)
        if proc.returncode:
            raise RuntimeError("T3 service installation failed")
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "t3code.service")
    start_services = bool(cfg["runtime"]["start_services"])
    if start_services:
        run("systemctl", "--user", "start", "t3code.service")
    _install_unit_asset("agentic-health.service", enable=False)
    _install_unit_asset("agentic-health.timer", enable=True, start=start_services)
    print(
        "T3 uses its supported service launcher. "
        "Configure providers and Connect through their normal authentication flows."
    )


def verify(component: str = "proxy") -> None:
    """Verify runtime file/unit prerequisites without modifying host state."""
    home = Path.home()
    expected = (
        (home / ".local/bin/cli-proxy-api", home / ".config/cli-proxy-api/config.yaml")
        if component == "proxy"
        else (home / ".config/systemd/user/t3code.service",)
    )
    if any(not p.exists() for p in expected):
        raise RuntimeError("Runtime prerequisites are incomplete")
    print(component + ": installed/configured; account authentication is a separate readiness check")


def proxy_key(home: Path, environment: Mapping[str, str]) -> str:
    """Resolve CLIPROXY_API_KEY from cliproxy.conf or the caller environment."""
    path = home / ".config/environment.d/cliproxy.conf"
    if path.exists():
        for line in path.read_text().splitlines():
            if line.startswith("CLIPROXY_API_KEY="):
                values = shlex.split(line.split("=", 1)[1], comments=True)
                if values:
                    return values[0]
    return environment.get("CLIPROXY_API_KEY", "")


def gateway_environment(home: Path, environment: Mapping[str, str], port: int = DEFAULT_PORT) -> dict[str, str]:
    """Build environment variables routing AGY through the loopback gateway with session isolation."""
    result = dict(environment)
    key = proxy_key(home, environment)
    if not key:
        raise ValueError("Missing CLIPROXY_API_KEY in ~/.config/environment.d/cliproxy.conf")
    headers = environment.get("AGY_LLM_GATEWAY_HEADERS", "")
    # Gateway requests omit conversation IDs. Without this header the proxy's
    # fallback hashes AGY's shared context, binding unrelated runs to one account.
    if not re.search(
        r"(?:^|[,\n])\s*(?:X-Session-ID|X-Http-Session-Id|Session-Id)\s*:",
        headers,
        re.IGNORECASE,
    ):
        headers += ("\n" if headers else "") + "X-Session-ID: " + str(uuid.uuid4())
    result.update(
        AGY_LLM_GATEWAY_URL=f"http://127.0.0.1:{port}",
        AGY_LLM_GATEWAY_API_KEY=key,
        AGY_LLM_GATEWAY_HEADERS=headers,
        AGY_LLM_GATEWAY_WIRE_PROTOCOL="genai",
        AGY_LLM_GATEWAY_MODELS=AGY_GATEWAY_MODELS,
    )
    return result


def run_agy(argv: list[str] | None = None) -> int:
    """Execute the official AGY binary with proxy gateway environment variables."""
    home = Path.home()
    executable = home / ".local/libexec/antigravity/agy"
    try:
        env = gateway_environment(home, os.environ, port=configured_port(home))
        os.execve(executable, [str(executable), *(argv or [])], env)
    except (OSError, ValueError) as error:
        print(f"agy proxy launcher: {error}", file=sys.stderr)
        return 1
    return 0


def parse_version(text: str) -> tuple[int, ...]:
    """Parse a dotted numeric version string into an integer tuple."""
    parts = [int(p) for p in re.findall(r"\d+", text)]
    if not parts:
        raise ValueError(f"Invalid version string: {text!r}")
    return tuple(parts)


def version_ge(a: str, b: str) -> bool:
    """Return True when dotted numeric version ``a`` is >= ``b``."""
    pa = parse_version(a)
    pb = parse_version(b)
    width = max(len(pa), len(pb))
    return pa + (0,) * (width - len(pa)) >= pb + (0,) * (width - len(pb))


def current_proxy_version(binary: Path) -> str:
    """Read the version string printed by ``cli-proxy-api -h``."""
    if not binary.exists():
        return ""
    try:
        proc = subprocess.run([str(binary), "-h"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in output.splitlines():
        match = re.match(r"^CLIProxyAPI Version:\s*([0-9.]+),", line.strip())
        if match:
            return match.group(1)
    return ""


def extract_claude_ua(binary_bytes: bytes) -> str | None:
    """Extract embedded ``claude-cli/<version>`` user-agent floor from the binary."""
    match = re.search(rb"claude-cli/(\d+(?:\.\d+)*)", binary_bytes)
    return match.group(1).decode("ascii") if match else None


def traffic_bytes(port: int = DEFAULT_PORT) -> int:
    """Return total TCP bytes sent+received across connections on ``port`` via ``ss``."""
    if not shutil.which("ss"):
        return 0
    try:
        proc = subprocess.run(
            ["ss", "-tinH", f"( sport = :{port} )"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    total = 0
    for match in re.finditer(r"bytes_(?:sent|received):(\d+)", proc.stdout or ""):
        total += int(match.group(1))
    return total


def wait_idle(
    port: int = DEFAULT_PORT,
    idle_seconds: int = 120,
    max_wait: int = 21600,
    poll_interval: int = 10,
) -> bool:
    """Wait until no TCP byte movement is observed on ``port`` for ``idle_seconds``.

    Fails safe (returns False) if ``ss`` is unavailable so an active proxy is never
    restarted solely because traffic could not be measured.
    """
    if not shutil.which("ss"):
        return False
    waited = 0
    quiet = 0
    before = traffic_bytes(port)
    while waited < max_wait:
        time.sleep(poll_interval)
        waited += poll_interval
        after = traffic_bytes(port)
        if after == before:
            quiet += poll_interval
            if quiet >= idle_seconds:
                return True
        else:
            quiet = 0
            before = after
    return False


def _port_listening(port: int) -> bool:
    if not shutil.which("ss"):
        return True
    try:
        proc = subprocess.run(
            ["ss", "-ltnH", f"( sport = :{port} )"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return bool((proc.stdout or "").strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _is_rate_limited_smoke_output(text: str) -> bool:
    lower = text.lower()
    return any(
        token in lower
        for token in (
            "(429)",
            "rate_limit_error",
            "exceed your account's rate limit",
            "are cooling down",
        )
    )


def _models_endpoint_healthy(port: int) -> tuple[bool, str]:
    key = proxy_key(Path.home(), os.environ)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models", headers=headers)
    try:
        with loopback_opener().open(req, timeout=15) as resp:
            if resp.status != 200:
                return False, f"/v1/models returned HTTP {resp.status}"
            payload = json.load(resp)
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                return False, "/v1/models returned unexpected payload"
            return True, f"{len(payload['data'])} models"
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return False, f"/v1/models failed: {exc}"


def _smoke_healthy(unit: str, port: int, smoke_model: str, poll_sleep: float = 3.0) -> tuple[bool, str]:
    for _ in range(6):
        time.sleep(poll_sleep)
        active = (
            subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", unit],
                check=False,
            ).returncode
            == 0
        )
        if active and _port_listening(port):
            break
    else:
        active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], check=False).returncode == 0
        if not active or not _port_listening(port):
            return False, "service inactive or port not listening"
    if shutil.which("claude"):
        try:
            proc = subprocess.run(
                ["claude", "-p", "--model", smoke_model, "reply ok"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            lines = combined.splitlines()
            last = lines[-1] if lines else ""
            if proc.returncode != 0 or "ok" not in last.lower():
                if _is_rate_limited_smoke_output(combined):
                    models_ok, models_detail = _models_endpoint_healthy(port)
                    if models_ok:
                        return True, f"ok (smoke model rate-limited; /v1/models reachable: {models_detail})"
                    return False, f"smoke rate-limited and {models_detail}"
                return False, f"smoke failed: {last}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"smoke failed: {exc}"
    return True, "ok"


def _fetch_latest_release(repo: str) -> dict:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _download_verified_asset(release: dict, asset_name: str, destination: Path) -> None:
    assets = {a["name"]: a for a in release.get("assets", [])}
    row = assets.get(asset_name)
    if not row:
        raise RuntimeError(f"Release asset missing: {asset_name}")
    digest = row.get("digest") or ""
    expected_sha256 = ""
    if digest.startswith("sha256:"):
        expected_sha256 = digest[7:].strip().lower()
    elif "checksums.txt" in assets:
        with urllib.request.urlopen(assets["checksums.txt"]["browser_download_url"], timeout=30) as resp:
            checksum_text = resp.read().decode("utf-8", errors="replace")
        for line in checksum_text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[-1].lstrip("*") == asset_name and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                expected_sha256 = parts[0].lower()
                break
    if not expected_sha256:
        raise RuntimeError("Release requires an upstream SHA-256 digest or checksums.txt entry")
    with urllib.request.urlopen(row["browser_download_url"], timeout=60) as resp, destination.open("wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    actual_sha256 = hashlib.sha256(destination.read_bytes()).hexdigest().lower()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(f"Checksum mismatch for {asset_name}")


def _prune_old_versions(versions_dir: Path, keep: int) -> None:
    binaries = sorted(
        (p for p in versions_dir.glob("cli-proxy-api-*") if p.is_file()),
        key=lambda p: parse_version(p.name.removeprefix("cli-proxy-api-")),
    )
    configs = sorted(
        (p for p in versions_dir.glob("config.yaml.*") if p.is_file()),
        key=lambda p: parse_version(p.name.removeprefix("config.yaml.")),
    )
    for old in binaries[:-keep] if keep > 0 else binaries:
        old.unlink(missing_ok=True)
    for old in configs[:-keep] if keep > 0 else configs:
        old.unlink(missing_ok=True)


def _atomic_install_binary(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name(dest.name + ".new")
    shutil.copyfile(src, staging)
    staging.chmod(0o755)
    staging.replace(dest)


def update_proxy(
    check_only: bool = False,
    now: bool = False,
    min_claude_ua: str = DEFAULT_MIN_CLAUDE_UA,
    smoke_model: str = DEFAULT_SMOKE_MODEL,
    port: int | None = None,
    idle_seconds: int = 120,
    idle_max_wait: int = 21600,
    keep: int = 3,
    repo: str = DEFAULT_REPO,
) -> int:
    """Idle-safe CLIProxyAPI self-updater with SHA-256, UA floor, smoke test, and rollback."""
    home = Path.home()
    port = configured_port(home) if port is None else port
    binary = home / ".local/bin/cli-proxy-api"
    config_path = home / ".config/cli-proxy-api/config.yaml"
    store = home / ".local/share/cli-proxy-api"
    versions_dir = store / "versions"
    status_file = store / "update-status.txt"
    unit = "cli-proxy-api.service"

    def log(msg: str) -> None:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{stamp} {msg}"
        print(line)
        try:
            store.mkdir(parents=True, exist_ok=True)
            with status_file.open("a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def notify_alert(msg: str) -> None:
        log(f"ALERT: {msg}")
        if shutil.which("notify-send"):
            # Without a desktop, D-Bus waits half a minute for a notification service that never starts.
            with contextlib.suppress(subprocess.TimeoutExpired):
                subprocess.run(
                    ["notify-send", "-u", "critical", "cli-proxy-api update", msg],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )

    cur = current_proxy_version(binary)
    try:
        release = _fetch_latest_release(repo)
        latest = str(release.get("tag_name", "")).lstrip("v")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        notify_alert(f"could not read latest release: {exc}")
        return 1

    if not cur or not latest:
        notify_alert(f"could not read versions (current='{cur}' latest='{latest}')")
        return 1

    if version_ge(cur, latest):
        print(f"The proxy is up to date, with version {cur}.")
        return 0

    if check_only:
        print(f"Version {latest} is out, and you have {cur}.\nRun: devbox proxy update")
        return 0

    log(f"update available: {cur} -> {latest}")
    arch = _arch_slug()
    asset_name = f"CLIProxyAPI_{latest}_linux_{arch}.tar.gz"

    with tempfile.TemporaryDirectory(prefix="cpa-update-") as tmp:
        tmp_dir = Path(tmp)
        archive = tmp_dir / asset_name
        try:
            _download_verified_asset(release, asset_name, archive)
        except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
            notify_alert(f"download/verification of {latest} failed: {exc}")
            return 1

        unpack = tmp_dir / "x"
        unpack.mkdir()
        try:
            safe_tar(archive, unpack)
        except (OSError, RuntimeError) as exc:
            notify_alert(f"extract failed: {exc}")
            return 1

        matches = list(unpack.rglob("cli-proxy-api"))
        if len(matches) != 1:
            notify_alert(f"unexpected release archive contents for {latest}")
            return 1
        new_bin = matches[0]
        new_bin.chmod(0o755)

        new_ver = current_proxy_version(new_bin)
        if new_ver != latest:
            notify_alert(f"downloaded binary reports '{new_ver}', expected {latest}; not installing")
            return 1

        ua = extract_claude_ua(new_bin.read_bytes())
        if ua is not None and not version_ge(ua, min_claude_ua):
            notify_alert(f"{latest} still presents claude-cli/{ua} (< {min_claude_ua}); not installing")
            return 1

        if not now:
            log(f"waiting for proxy idle ({idle_seconds}s quiet, max {idle_max_wait}s)")
            if not wait_idle(port=port, idle_seconds=idle_seconds, max_wait=idle_max_wait):
                log("proxy never idle; will retry next run")
                return 0

        versions_dir.mkdir(parents=True, exist_ok=True)
        backup_bin = versions_dir / f"cli-proxy-api-{cur}"
        backup_cfg = versions_dir / f"config.yaml.{cur}"
        shutil.copy2(binary, backup_bin)
        if config_path.exists():
            shutil.copy2(config_path, backup_cfg)
        staged_new = versions_dir / f"cli-proxy-api-{latest}"
        shutil.copyfile(new_bin, staged_new)
        staged_new.chmod(0o755)
        _atomic_install_binary(staged_new, binary)
        subprocess.run(["systemctl", "--user", "restart", unit], check=False)

        ok, detail = _smoke_healthy(unit, port, smoke_model)
        if ok:
            version_file = binary.with_name("cli-proxy-api.agentic-version")
            if version_file.exists():
                version_file.write_text(latest + "\n")
                binary.with_name("cli-proxy-api.agentic-updated").write_text(latest + "\n")
            log(f"installed {latest} (was {cur}, claude-cli/{ua or 'unknown'})")
            _prune_old_versions(versions_dir, keep)
            return 0

        notify_alert(f"{latest} unhealthy after restart ({detail}); rolling back to {cur}")
        _atomic_install_binary(backup_bin, binary)
        if backup_cfg.exists():
            shutil.copy2(backup_cfg, config_path)
        subprocess.run(["systemctl", "--user", "restart", unit], check=False)
        rb_ok, rb_detail = _smoke_healthy(unit, port, smoke_model)
        if rb_ok:
            log(f"rollback to {cur} ok")
        else:
            notify_alert(f"rollback to {cur} ALSO unhealthy ({rb_detail})")
        return 1


def _header(signals: Mapping[str, object], name: str):
    target = name.lower()
    for key, value in signals.items():
        if key.lower() == target:
            return value
    return None


def _parse_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_cds_signals(auth_dir: str | Path) -> dict[str, dict]:
    """Map auth_id -> cooldown_signals from persisted .cds cooldown files."""
    out: dict[str, dict] = {}
    base = Path(auth_dir)
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.cds")):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for record in doc.get("records") or []:
            signals = record.get("cooldown_signals")
            auth_id = record.get("auth_id") or doc.get("auth_id")
            if signals and auth_id:
                out[auth_id] = signals
    return out


def classify(auth: dict, now: float, fallback_signals: dict | None = None) -> tuple[int, float | None, float | None]:
    """Return ``(class, reset_epoch_or_None, utilization)`` for one Claude auth."""
    signals = (auth.get("quota") or {}).get("signals") or fallback_signals or {}
    reset = _parse_float(_header(signals, H_RESET_7D))
    util = _parse_float(_header(signals, H_UTIL_7D))
    status = str(_header(signals, H_STATUS_7D) or "").lower()

    if auth.get("unavailable") or str(auth.get("status") or "").lower() == "error":
        return CLASS_EXHAUSTED, reset if reset and reset > now else None, util
    if reset is None:
        return CLASS_PROBE, None, None
    if reset <= now:
        steps = int((now - reset) // WEEK) + 1
        return CLASS_ACTIVE, reset + steps * WEEK, 0.0
    if reset > now + MAX_AHEAD:
        return CLASS_PROBE, None, None
    if status == "rejected" or (util is not None and util >= EXHAUSTED_UTIL):
        return CLASS_EXHAUSTED, reset, util
    util = util if util is not None else 0.0
    reset_5h = _parse_float(_header(signals, H_RESET_5H))
    if str(_header(signals, H_STATUS_5H) or "").lower() == "rejected" and reset_5h and reset_5h > now:
        return CLASS_PAUSED, reset, util
    return CLASS_ACTIVE, reset, util


def rank(
    auths: list[dict],
    now: float,
    cds_signals: dict[str, dict] | None = None,
) -> list[tuple[str, int, float | None, float | None, int]]:
    """Return ``[(name, class, reset, util, priority)]`` ordered best-first."""
    cds_signals = cds_signals or {}
    rows = []
    for auth in auths:
        cls, reset, util = classify(auth, now, cds_signals.get(auth["name"]))
        rows.append((auth["name"], cls, reset, util))
    rows.sort(
        key=lambda r: (
            r[1],
            r[2] if r[2] is not None else float("inf"),
            r[3] if r[3] is not None else 0.0,
            r[0],
        )
    )
    total = len(rows)
    return [(name, cls, reset, util, total - i) for i, (name, cls, reset, util) in enumerate(rows)]


def _management_request(method: str, url: str, secret: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + secret)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = loopback_opener()
    with opener.open(req, timeout=15) as resp:
        return json.loads(resp.read().decode() or "{}")


def _fmt_reset(reset: float | None) -> str:
    if reset is None:
        return "unknown"
    return time.strftime("%a %d %b %H:%M", time.localtime(reset))


def rank_accounts(
    base: str | None = None,
    secret_file: str | Path | None = None,
    auth_dir: str | Path | None = None,
    from_file: str | Path | None = None,
    dry_run: bool = False,
) -> list[dict]:
    """Rank Claude OAuth accounts by soonest 7d reset and optionally PATCH priorities."""
    home = Path.home()
    resolved_base = base if base is not None else f"http://127.0.0.1:{configured_port(home)}/v0/management"
    resolved_secret = (
        Path(secret_file) if secret_file is not None else home / ".config/cli-proxy-api/management-secret.txt"
    )
    resolved_auth_dir = Path(auth_dir) if auth_dir is not None else home / ".config/cli-proxy-api/auths"

    secret: str | None = None
    if from_file is not None:
        payload = json.loads(Path(from_file).read_text())
    else:
        secret = resolved_secret.read_text().strip()
        payload = _management_request("GET", resolved_base.rstrip("/") + "/auth-files", secret)

    claude = [
        f
        for f in payload.get("files", [])
        if (f.get("provider") or f.get("type")) == "claude" and not f.get("disabled")
    ]
    now = time.time()
    ranking = rank(claude, now, load_cds_signals(resolved_auth_dir))
    current = {f["name"]: f.get("priority") for f in claude}

    changed = 0
    results: list[dict] = []
    print(f"{'Order':<5}  {'State':<9}  {'Used':<4}  {'Resets':<16}  Account")
    for name, cls, reset, util, priority in ranking:
        util_text = "?" if util is None else f"{util:.0%}"
        action = "keep"
        if current.get(name) != priority:
            action = "set"
            if not dry_run and from_file is None and secret is not None:
                _management_request(
                    "PATCH",
                    resolved_base.rstrip("/") + "/auth-files/fields",
                    secret,
                    {"name": name, "priority": priority},
                )
            changed += 1
        position = len(results) + 1
        print(f"{position:<5}  {CLASS_NAMES[cls]:<9}  {util_text:<4}  {_fmt_reset(reset):<16}  {name}")
        results.append(
            {
                "name": name,
                "class": CLASS_NAMES[cls],
                "reset": reset,
                "utilization": util,
                "old_priority": current.get(name),
                "priority": priority,
                "action": action,
            }
        )
    if not changed:
        print("\nThe order is already right.")
    elif dry_run or from_file is not None:
        print("\nThe order would change. Nothing was changed.")
    else:
        print("\nThe proxy now uses the accounts in this order.")
    return results


def proxy_status(port: int | None = None) -> dict:
    """Inspect local proxy installation, unit state, and readiness."""
    home = Path.home()
    port = configured_port(home) if port is None else port
    binary = home / ".local/bin/cli-proxy-api"
    config_file = home / ".config/cli-proxy-api/config.yaml"
    unit = "cli-proxy-api.service"
    active = "unknown"
    if shutil.which("systemctl"):
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            check=False,
        )
        active = (proc.stdout or proc.stderr or "").strip() or ("active" if proc.returncode == 0 else "inactive")
    return {
        "installed": binary.is_file(),
        "version": current_proxy_version(binary),
        "config_present": config_file.is_file(),
        "credential_configured": bool(_proxy_api_key(home)),
        "service_state": active,
        "port": port,
        "ready": ready(port),
    }


def show_status(info: dict) -> None:
    port = info["port"]
    if not info["installed"]:
        row = "FAIL", "not installed. Run: devbox setup --only runtime.proxy --apply"
    elif info["service_state"] != "active":
        row = "FAIL", f"the service is {info['service_state']}. Run: systemctl --user restart cli-proxy-api"
    elif not info["ready"]:
        row = "FAIL", f"runs on port {port}, but offers no models. Run: journalctl --user -u cli-proxy-api -n 50"
    else:
        row = "ok", f"version {info['version'] or 'unknown'} answers on port {port}"
    show_row(row[0], "proxy", row[1])


def run_cli(argv: list[str] | None = None) -> int:
    """Dispatch ``devbox proxy {status,update,rank,agy,ready}`` CLI commands."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "agy":
        return run_agy(args_list[1:])

    parser = argparse.ArgumentParser(prog="devbox proxy", description="Look after the model proxy, CLIProxyAPI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="show whether it works")
    p_status.add_argument("--port", type=int, default=None)
    p_status.add_argument("--json", action="store_true")

    p_ready = sub.add_parser("ready", help="exit with 0 once it works, for scripts")
    p_ready.add_argument("--port", type=int, default=None)
    p_ready.add_argument("--wait", type=int, default=0)

    p_update = sub.add_parser("update", help="update it once no agent uses it; --check only looks")
    p_update.add_argument("--now", action="store_true")
    p_update.add_argument("--check", action="store_true")
    p_update.add_argument("--min-claude-ua", default=DEFAULT_MIN_CLAUDE_UA)
    p_update.add_argument("--smoke-model", default=DEFAULT_SMOKE_MODEL)
    p_update.add_argument("--port", type=int, default=None)

    p_rank = sub.add_parser("rank", help="use the Claude account first whose quota resets first")
    p_rank.add_argument("--base", default=None)
    p_rank.add_argument("--secret-file", default=None)
    p_rank.add_argument("--auth-dir", default=None)
    p_rank.add_argument("--from-file", default=None)
    p_rank.add_argument("--dry-run", action="store_true")

    sub.add_parser("agy", help="run agy through the proxy")

    ns = parser.parse_args(args_list)
    if ns.command == "status":
        info = proxy_status(port=ns.port)
        if ns.json:
            print(json.dumps(info, indent=2))
        else:
            show_status(info)
        return 0
    if ns.command == "ready":
        return 0 if proxy_ready(port=ns.port, wait=ns.wait) else 1
    if ns.command == "update":
        return update_proxy(
            check_only=ns.check,
            now=ns.now,
            min_claude_ua=ns.min_claude_ua,
            smoke_model=ns.smoke_model,
            port=ns.port,
        )
    if ns.command == "rank":
        try:
            rank_accounts(
                base=ns.base,
                secret_file=ns.secret_file,
                auth_dir=ns.auth_dir,
                from_file=ns.from_file,
                dry_run=ns.dry_run,
            )
            return 0
        except (OSError, ValueError, urllib.error.URLError) as exc:
            print(f"devbox proxy: the accounts could not be read: {exc}", file=sys.stderr)
            return 1
    return 1


if __name__ == "__main__":
    sys.exit(run_cli())
