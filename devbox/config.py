"""Layered configuration, schema validation, planning helpers, and safe file/release primitives."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import platform
import re
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

BUDGETS = (
    "os-apps",
    "system-snapshots",
    "swap",
    "project-source-and-data",
    "git-history",
    "project-dependencies",
    "build-artifacts",
    "toolchains",
    "package-caches",
    "other-caches",
    "agent-state",
    "containers",
    "browser-runtimes",
    "application-state",
    "personal-files-and-downloads",
    "system-logs-and-caches",
    "model-weights",
    "virtual-machines",
    "android-sdk-and-emulators",
    "encrypted-overhead-and-other",
)

TOOLS = ("opencode", "codex", "claude-code", "cursor", "antigravity", "t3code", "tailscale")

COMPONENTS = {
    "base": ("packages", "node"),
    "dev-tools": TOOLS,
    "runtime": ("proxy", "t3"),
    "startup": ("ssh", "home", "workspace", "health"),
    "storage": ("audit", "system", "limits"),
    "sleepless": ("cli", "power"),
    "hooks": ("alert",),
}

STAGES = {
    "base": ("install",),
    "dev-tools": ("install", "verify"),
    "runtime": ("install", "configure", "verify"),
    "startup": ("configure", "verify"),
    "storage": ("configure", "verify"),
    "sleepless": ("configure", "verify"),
    "hooks": ("configure", "verify"),
}

OS_CHOICES = {
    "linuxmint": ("Linux Mint 22.3 Cinnamon", "https://linuxmint.com/download.php"),
    "ubuntu": ("Ubuntu 24.04 LTS desktop/server", "https://ubuntu.com/download"),
    "debian": ("Debian stable (12 or newer)", "https://www.debian.org/distrib/"),
}

PROFILES = ("minimal", "headless-heavy", "desktop", "existing-machine")

DEFAULTS = json.loads((ROOT / "config/defaults.json").read_text())


def runtime_config() -> dict:
    """Return provisioning config passed down to a step subprocess."""
    return json.loads(os.environ["AGENTIC_CONFIG_JSON"])


def run(*args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(list(args), check=False)
    if result.returncode:
        raise RuntimeError(Path(args[0]).name + " failed")
    return result


def download(url: str, path: str | Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as r, Path(path).open("wb") as f:
        while True:
            block = r.read(1024 * 1024)
            if not block:
                break
            f.write(block)


def safe_tar(archive: str | Path, destination: str | Path) -> None:
    with tarfile.open(archive) as t:
        for member in t.getmembers():
            name = Path(member.name)
            if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
                raise RuntimeError("Unsupported archive member")
        # The fallback covers Python 3.10 and 3.11 point releases without PEP 706.
        t.extraction_filter = getattr(tarfile, "data_filter", lambda member, _path: member)
        t.extractall(destination)


def managed_write(path: str | Path, data: bytes, mode: int = 0o600) -> None:
    """Preserve arbitrary user files; only update files matching our recorded hash."""
    path = Path(path).expanduser()
    stamp = path.with_name(path.name + ".agentic-sha256")
    if path.is_symlink() or stamp.is_symlink():
        raise RuntimeError("Managed file cannot be a symlink")
    if path.exists() and (
        not stamp.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != stamp.read_text().strip()
    ):
        if path.read_bytes() == data:
            return
        raise RuntimeError("Existing unmanaged or modified config preserved: " + str(path))
    for parent in path.parents:
        if parent.is_symlink():
            raise RuntimeError("Managed parent cannot be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)

    def replace(target: Path, content: bytes, permissions: int) -> None:
        fd, name = tempfile.mkstemp(prefix=target.name + ".agentic-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                os.fchmod(out.fileno(), permissions)
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            Path(name).replace(target)
        finally:
            Path(name).unlink(missing_ok=True)

    replace(path, data, mode)
    replace(stamp, (hashlib.sha256(data).hexdigest() + "\n").encode(), 0o600)


def checked_release(repo: str, version: str, asset: str, destination: str | Path) -> None:
    url = f"https://api.github.com/repos/{repo}/releases/tags/v{version}"
    with urllib.request.urlopen(url, timeout=30) as r:
        release = json.load(r)
    row = next((a for a in release["assets"] if a["name"] == asset), None)
    if not row or not (row.get("digest") or "").startswith("sha256:"):
        raise RuntimeError("Release requires an upstream SHA-256 asset digest")
    download(row["browser_download_url"], destination)
    if hashlib.sha256(Path(destination).read_bytes()).hexdigest() != row["digest"][7:]:
        raise RuntimeError("Release checksum mismatch")


def merge(base: dict, overlay: dict, path: str = "") -> dict:
    if not isinstance(overlay, dict):
        raise ValueError("Config root must be an object")
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if key not in base and path not in ("storage.budgets_gib.",):
            raise ValueError("Unknown setting: " + path + key)
        if isinstance(base.get(key), dict):
            if not isinstance(value, dict):
                raise ValueError(path + key + " must be an object")
            result[key] = merge(base[key], value, path + key + ".")
        else:
            result[key] = copy.deepcopy(value)
    return result


def override(cfg: dict, assignment: str) -> dict:
    if "=" not in assignment:
        raise ValueError("--set expects key=value")
    key, value = assignment.split("=", 1)
    with contextlib.suppress(json.JSONDecodeError):
        value = json.loads(value)
    tree: object = value
    for part in reversed(key.split(".")):
        tree = {part: tree}
    return merge(cfg, tree)  # type: ignore[arg-type]


def validate(cfg: dict) -> dict:
    def enum(path: str, choices: tuple[str, ...]) -> None:
        node = cfg
        for k in path.split("."):
            node = node[k]
        if node not in choices:
            raise ValueError(path + " must be one of " + ", ".join(choices))

    if type(cfg["version"]) is not int or cfg["version"] != 1:
        raise ValueError("Unsupported config version")
    enum("machine.os", ("auto", *OS_CHOICES))
    enum("machine.role", ("headless", "desktop"))
    enum("storage.profile", ("heavy", "balanced"))
    enum("startup.home_policy", ("auto", "ecryptfs", "mounted"))
    enum("sleepless.mode", ("unchanged", "always-on", "normal"))
    if not isinstance(cfg["packages"], list) or any(
        not isinstance(x, str) or x not in COMPONENTS for x in cfg["packages"]
    ):
        raise ValueError("Invalid package selection")
    for package, known in COMPONENTS.items():
        values = cfg[package]["components"]
        if not isinstance(values, list) or any(not isinstance(x, str) or x not in known for x in values):
            raise ValueError("Invalid " + package + " components")
    bool_checks = [
        ("dev-tools", "desktop"),
        ("runtime", "start_services"),
        ("runtime", "proxy_auto_update"),
        ("runtime", "proxy_rank_accounts"),
        ("runtime", "agy_launcher"),
        ("startup", "keep_unlocked"),
        ("storage", "timers"),
        ("storage", "cleanup"),
        ("storage", "memory_zswap"),
        ("hooks", "claude_flow"),
        ("network", "join"),
        ("network", "oidc_renew"),
    ]
    for package, key in bool_checks:
        if type(cfg[package][key]) is not bool:
            raise ValueError(package + "." + key + " must be a boolean")
    for key in ("proxy_port", "t3_port"):
        if type(cfg["runtime"][key]) is not int or not 1024 <= cfg["runtime"][key] <= 65535:
            raise ValueError("Runtime ports must be integers from 1024 through 65535")
    if cfg["runtime"]["proxy_port"] == cfg["runtime"]["t3_port"]:
        raise ValueError("Proxy and T3 ports must differ")
    limits = cfg["runtime"]["limits"]
    for key, value in limits.items():
        if type(value) is not int or not 0 <= value <= 100000:
            raise ValueError("Invalid runtime limit " + key)
    if limits["memory_high_gib"] and limits["memory_max_gib"] and limits["memory_high_gib"] > limits["memory_max_gib"]:
        raise ValueError("MemoryHigh must not exceed MemoryMax")
    for key, low, high in [("poll_interval", 5, 300), ("health_interval", 30, 3600)]:
        n = cfg["startup"][key]
        if type(n) is not int or not low <= n <= high:
            raise ValueError("Invalid startup." + key)
    for section, key in [("base", "node_version"), ("runtime", "proxy_version")]:
        if not isinstance(cfg[section][key], str) or not re.fullmatch(r"\d+(\.\d+\.\d+)?", cfg[section][key]):
            raise ValueError("Invalid " + section + "." + key)
    if not isinstance(cfg["storage"]["budgets_gib"], dict):
        raise ValueError("storage.budgets_gib must be an object")
    if "." not in cfg["runtime"]["proxy_version"]:
        raise ValueError("runtime.proxy_version must be an exact release")
    major = int(cfg["base"]["node_version"].split(".")[0])
    parts = [int(part) for part in cfg["base"]["node_version"].split(".")]
    if (
        major < 22
        or major == 23
        or (len(parts) > 1 and ((major == 22 and parts[1] < 16) or (major == 24 and parts[1] < 10)))
    ):
        raise ValueError("Use Node 22.16+, 24.10+ or newer")
    for key, value in cfg["dev-tools"]["versions"].items():
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            raise ValueError("Invalid tool version " + key)
    for key, value in cfg["storage"]["budgets_gib"].items():
        if (
            not isinstance(key, str)
            or key not in BUDGETS
            or type(value) not in (int, float)
            or not 0 <= value <= 100000
        ):
            raise ValueError("Invalid storage budget")
    for key, value in cfg["storage"]["agent_limits"].items():
        low, high = (0, 100000) if key == "cpu_quota_percent" else (1, 10000)
        if type(value) is not int or not low <= value <= high:
            raise ValueError("Invalid storage.agent_limits." + key)
    server = cfg["network"]["login_server"]
    if not isinstance(server, str) or (server and not re.fullmatch(r"https://[A-Za-z0-9.:-]+/?", server)):
        raise ValueError("login_server must be an HTTPS origin")
    account = cfg["network"]["account"]
    if not isinstance(account, str) or (account and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", account)):
        raise ValueError("network.account must be an email address or empty")
    if not isinstance(cfg["startup"]["authorized_keys"], str) or not cfg["startup"]["authorized_keys"]:
        raise ValueError("authorized_keys must be a path")
    return cfg


def os_info(path: Path = Path("/etc/os-release")) -> dict[str, str]:
    rows: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            rows[k] = v.strip("\"'")
    return rows


def selections(cfg: dict, only: str | None) -> list[tuple[str, str]]:
    chosen: list[tuple[str, str]] = []
    for selector in only.split(",") if only is not None else cfg["packages"]:
        parts = selector.split(".")
        package = parts[0]
        if package not in COMPONENTS or len(parts) > 2:
            raise ValueError("Unknown selector: " + selector)
        components = [parts[1]] if len(parts) == 2 else cfg[package]["components"]
        if any(c not in COMPONENTS[package] for c in components):
            raise ValueError("Unknown selector: " + selector)
        for component in components:
            if (package, component) not in chosen:
                chosen.append((package, component))
    order = list(COMPONENTS)
    return sorted(chosen, key=lambda pair: (order.index(pair[0]), COMPONENTS[pair[0]].index(pair[1])))


def plan(
    cfg: dict,
    only: str | None = None,
    stage: str = "all",
    actual: dict[str, str] | None = None,
    arch: str | None = None,
) -> dict:
    selected = selections(cfg, only)
    actual = actual or os_info()
    arch = arch or platform.machine()
    problems = []
    if actual.get("ID") not in OS_CHOICES:
        problems.append(
            "Supported provisioning hosts are Linux Mint, Ubuntu and Debian; other distributions need adapters"
        )
    if cfg["machine"]["os"] != "auto" and cfg["machine"]["os"] != actual.get("ID"):
        problems.append("Selected OS differs from installed OS; complete the OS installation handoff first")
    if arch not in ("x86_64", "aarch64", "arm64"):
        problems.append("Unsupported CPU architecture: " + arch)
    if arch != "x86_64" and any(
        p == "dev-tools" and cfg["dev-tools"]["desktop"] and c in ("cursor", "antigravity", "t3code")
        for p, c in selected
    ):
        problems.append("Selected desktop/Antigravity assets currently require x86_64")
    steps = []
    for p, c in selected:
        for action in STAGES[p]:
            if stage != "all" and action != stage:
                continue
            if p == "runtime" and action == "install" and c == "t3":
                continue  # dev-tools owns its binary
            if p == "sleepless" and c == "power" and cfg[p]["mode"] == "unchanged":
                continue
            steps.append({"package": p, "component": c, "stage": action})
    steps.sort(key=lambda row: (("install", "configure", "verify").index(row["stage"]), row["package"] == "startup"))
    if not steps:
        problems.append("The selection has no actions in this stage")
    return {
        "os": actual.get("ID"),
        "architecture": arch,
        "steps": steps,
        "errors": problems,
        "notes": [
            "Selection is additive: unselected packages are never removed.",
            "Provider/OIDC authentication and disk installation are explicit setup steps.",
            "Startup components always include their required mount-safety checks.",
            "Existing startup selections are retained when adding components.",
            "Missing T3 service installation starts T3 and requires runtime.start_services=true.",
        ],
    }


def parse_env_file(path: Path, allowed: set[str] | None = None) -> dict[str, str]:
    """Parse key=value lines as data; never execute shell syntax."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k = k.strip()
        if not sep or (allowed is not None and k not in allowed):
            raise ValueError(
                ".env permits only " + ", ".join(sorted(allowed or ())) + "; use JSON for settings"
                if allowed is not None
                else f"Invalid env line in {path}"
            )
        result[k] = v.strip().strip("\"'")
    return result


def environment(cfg: dict) -> dict[str, str]:
    env = os.environ.copy()
    for k, v in parse_env_file(ROOT / ".env", allowed={"TAILSCALE_AUTHKEY"}).items():
        env.setdefault(k, v)
    env.update(
        AGENTIC_CONFIG_JSON=json.dumps(cfg),
        AGENTIC_DESKTOP=str(cfg["dev-tools"]["desktop"]).lower(),
        CURSOR_VERSION=cfg["dev-tools"]["versions"]["cursor"],
        CODEX_VERSION=cfg["dev-tools"]["versions"]["codex"],
        ANTIGRAVITY_APP_VERSION=cfg["dev-tools"]["versions"]["antigravity_app"],
        ANTIGRAVITY_APP_BUILD=cfg["dev-tools"]["versions"]["antigravity_app_build"],
        ANTIGRAVITY_IDE_VERSION=cfg["dev-tools"]["versions"]["antigravity_ide"],
        ANTIGRAVITY_IDE_BUILD=cfg["dev-tools"]["versions"]["antigravity_ide_build"],
        TAILSCALE_LOGIN_SERVER=cfg["network"]["login_server"],
        AGENTIC_TAILSCALE_JOIN=str(cfg["network"]["join"]).lower(),
    )
    home = Path.home()
    env["PATH"] = (
        str(home / ".local/share/agentic-box/node/current/bin")
        + ":"
        + str(home / ".local/bin")
        + ":"
        + str(home / ".opencode/bin")
        + ":"
        + env.get("PATH", "")
    )
    env["NPM_CONFIG_PREFIX"] = str(home / ".local")
    return env


def load_config(
    profile: str | None = None,
    config_files: list[str] | None = None,
    overrides: list[str] | None = None,
) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if profile:
        cfg = merge(cfg, json.loads((ROOT / "config/profiles" / f"{profile}.json").read_text()))
    for path in config_files or []:
        cfg = merge(cfg, json.loads(Path(path).read_text()))
    for assignment in overrides or []:
        cfg = override(cfg, assignment)
    return validate(cfg)


def save_config(path: str | Path, cfg: dict) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    return target
