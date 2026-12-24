#!/usr/bin/python3
"""Linux devbox storage accounting, conservative maintenance, and policy setup.

Python 3.10+ standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import heapq
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

GIB = 1024**3
_DEFAULT_HOME = Path.home()
HOME = _DEFAULT_HOME
_DEFAULT_STATE = Path(os.environ.get("XDG_STATE_HOME", _DEFAULT_HOME / ".local/state")) / "dev-storage"
_DEFAULT_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", _DEFAULT_HOME / ".config")) / "dev-storage/config.json"
STATE = _DEFAULT_STATE
CONFIG = _DEFAULT_CONFIG

# Only disposable download caches/logs. Never browser profiles, agent state,
# dependencies, build trees, worktrees, databases, volumes, or credentials.
CACHE_PATHS = (".cache/pip", ".cache/uv", ".npm/_cacache", ".npm/_logs")
ACTIVE_TOOLS = {"npm", "pnpm", "yarn", "bun", "pip", "pip3", "uv"}
PREFIXES = {
    ".t3/runtime": "toolchains",
    ".t3/worktrees": "project-source-and-data",
    ".t3/tools": "toolchains",
    ".docker": "containers",
    ".android": "android-sdk-and-emulators",
    "Android": "android-sdk-and-emulators",
    ".local/bin": "toolchains",
    ".local/lib": "toolchains",
    ".t3/userdata/worktrees": "project-source-and-data",
    ".t3": "agent-state",
    ".codex": "agent-state",
    ".claude": "agent-state",
    ".gemini": "agent-state",
    ".openclaw": "agent-state",
    ".local/share/opencode": "agent-state",
    ".local/state/opencode": "agent-state",
    ".npm": "package-caches",
    ".pnpm-store": "package-caches",
    ".local/share/pnpm/store": "package-caches",
    ".cache/pip": "package-caches",
    ".cache/uv": "package-caches",
    ".cache/yarn": "package-caches",
    ".cache/Homebrew": "package-caches",
    ".cache/ms-playwright": "browser-runtimes",
    ".cache/puppeteer": "browser-runtimes",
    ".nvm": "toolchains",
    ".bun": "toolchains",
    ".local/share/mise": "toolchains",
    ".rustup": "toolchains",
    ".cargo": "toolchains",
    ".local/share/uv": "toolchains",
    ".cache/huggingface": "model-weights",
    ".ollama": "model-weights",
    ".local/share/containers": "containers",
    ".local/share/docker": "containers",
    "Downloads": "personal-downloads",
    "Documents": "personal-files",
    "Pictures": "personal-files",
    "Videos": "personal-files",
    "Music": "personal-files",
    ".local/share/Trash": "trash",
    ".cache": "other-caches",
    ".config": "application-state",
    ".cursor": "editors",
    ".vscode": "editors",
    ".local/share/flatpak": "desktop-apps",
    "snap": "desktop-apps",
}
SORTED_PREFIXES = sorted(PREFIXES, key=len, reverse=True)

USER_TIMERS = (
    "dev-storage-check.timer",
    "dev-storage-audit.timer",
    "dev-storage-maintain.timer",
)

USER_UNITS = (
    "dev-storage-audit.service",
    "dev-storage-audit.timer",
    "dev-storage-check.service",
    "dev-storage-check.timer",
    "dev-storage-maintain.service",
    "dev-storage-maintain.timer",
    "devbox-agents.slice",
    "devbox-builds.slice",
    "app-t3code-agents-devbox-agents.slice",
    "app-t3code-agents-devbox-builds.slice",
)

JOURNALD_CONF = """\
[Journal]
SystemMaxUse=512M
RuntimeMaxUse=128M
SystemKeepFree=2G
MaxRetentionSec=14day
"""

SYSCTL_CONF = """\
# Bound writeback buffering on development hosts with concurrent builds.
vm.dirty_background_bytes=67108864
vm.dirty_bytes=536870912
"""

SYSTEM_AUDIT_SERVICE = """\
[Unit]
Description=Read-only system storage audit excluding encrypted-home backing files

[Service]
Type=oneshot
Environment=XDG_STATE_HOME=/var/lib
ExecStart=/usr/bin/python3 /usr/local/lib/dev-storage/dev_storage_linux.py \\
    audit --scheduled --root / --exclude /home/.ecryptfs
Nice=19
IOSchedulingClass=idle
CPUQuota=25%
MemoryHigh=512M
MemoryMax=1G
TimeoutStartSec=4h
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/dev-storage
"""

SYSTEM_AUDIT_TIMER = """\
[Unit]
Description=Daily idle opportunity for weekly system storage audit

[Timer]
OnCalendar=*-*-* 03:00:00
RandomizedDelaySec=45min
Persistent=true

[Install]
WantedBy=timers.target
"""


def _home() -> Path:
    if HOME != _DEFAULT_HOME:
        return HOME
    return Path.home()


def _xdg_config_home() -> Path:
    val = os.environ.get("XDG_CONFIG_HOME")
    if val:
        return Path(val)
    return _home() / ".config"


def _xdg_state_home() -> Path:
    val = os.environ.get("XDG_STATE_HOME")
    if val:
        return Path(val)
    return _home() / ".local/state"


def _config_path() -> Path:
    if CONFIG != _DEFAULT_CONFIG:
        return CONFIG
    return _xdg_config_home() / "dev-storage/config.json"


def _state_dir() -> Path:
    if STATE != _DEFAULT_STATE:
        return STATE
    return _xdg_state_home() / "dev-storage"


def run(*args: str) -> subprocess.CompletedProcess:
    """Execute a command and raise RuntimeError on non-zero exit."""
    result = subprocess.run(list(args), check=False)
    if result.returncode:
        raise RuntimeError(Path(args[0]).name + " failed")
    return result


def stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise RuntimeError("Managed file cannot be a symlink: " + str(path))
    for parent in path.parents:
        if parent.is_symlink():
            raise RuntimeError("Managed parent cannot be a symlink: " + str(parent))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        Path(tmp_name).replace(path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _managed_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    stamp = path.with_name(path.name + ".agentic-sha256")
    if path.is_symlink() or stamp.is_symlink():
        raise RuntimeError("Managed file cannot be a symlink: " + str(path))
    if path.exists() and (
        not stamp.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != stamp.read_text().strip()
    ):
        if path.read_bytes() == data:
            return
        raise RuntimeError("Existing unmanaged or modified unit preserved: " + str(path))
    _atomic_write_bytes(path, data, mode=mode)
    _atomic_write_bytes(stamp, (hashlib.sha256(data).hexdigest() + "\n").encode(), mode=0o600)


def atomic_json(path: str | Path, value: object) -> None:
    path = Path(path)
    if path.is_symlink():
        raise RuntimeError("Storage configuration symlink preserved; manage its target explicitly")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lock(name: str = "maintenance"):
    state = _state_dir()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / f"{name}.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def filesystem(path: str | Path) -> dict:
    s = os.statvfs(path)
    total = s.f_blocks * s.f_frsize
    free = s.f_bfree * s.f_frsize
    available = s.f_bavail * s.f_frsize
    return {
        "path": str(path),
        "device": Path(path).stat().st_dev,
        "total": total,
        "used": total - free,
        "free": free,
        "available": available,
        "reserved_unavailable": free - available,
        "inodes": s.f_files,
        "inodes_used": s.f_files - s.f_ffree,
    }


def size(count: float) -> str:
    """Write a number of bytes for a person."""
    unit, value = ("GiB", count / GIB) if count >= GIB else ("MiB", count / 1024**2)
    return f"{value:.0f} {unit}" if value >= 10 else f"{value:.1f} {unit}"


def space_row(volumes: list[dict]) -> list[tuple[str, str, str]]:
    """Return the free space for a report, unless a warning already names it."""
    return [
        ("ok", "disk", f"{size(volume['available'])} free of {size(volume['total'])}")
        for volume in volumes[:1]
        if not volume.get("low")
    ]


def category(path: Path, home: Path | None = None) -> str:
    home = _home() if home is None else home
    try:
        rel = path.relative_to(home).as_posix()
    except ValueError:
        text = str(path)
        for prefix, kind in (
            ("/timeshift", "system-snapshots"),
            ("/var/lib/docker", "containers"),
            ("/var/lib/containerd", "containers"),
            ("/var/lib/libvirt", "virtual-machines"),
            ("/var/log", "system-logs"),
            ("/var/cache", "system-caches"),
            ("/home/.ecryptfs", "encrypted-home-backing"),
            ("/home/linuxbrew", "toolchains"),
            ("/swapfile", "swap"),
        ):
            if text == prefix or text.startswith(prefix + "/"):
                return kind
        return "system-and-other-users"
    owner = None
    for prefix in SORTED_PREFIXES:
        if rel == prefix or rel.startswith(prefix + "/"):
            owner = PREFIXES[prefix]
            break
    if owner and owner != "project-source-and-data":
        return owner
    parts = path.relative_to(home).parts
    if "node_modules" in parts or ".venv" in parts or "venv" in parts:
        return "project-dependencies"
    if ".git" in parts:
        return "git-history"
    if any(p in {".next", ".nuxt", ".turbo", "target", ".gradle", "build", "dist"} for p in parts):
        return "build-artifacts"
    if owner == "project-source-and-data" or (
        parts
        and parts[0]
        in {
            "Development",
            "refs",
            "agentic-box-setup",
            "tailnet-devbox",
        }
    ):
        return "project-source-and-data"
    return "other-home-files"


def scan(
    roots: Sequence[str | Path],
    excludes: tuple[str, ...] | list[str] = (),
    home: Path | None = None,
    progress: bool = False,
    backing_root: str | Path | None = None,
) -> dict:
    """One pass, st_blocks accounting, same-device, no links, unique hardlinks.

    Categories are exclusive. Directory detail is hierarchical and must not be
    summed. For snapshots, shared inodes belong to the first encountered path.
    """
    home = _home() if home is None else home
    seen: set[tuple[int, int]] = set()
    categories: Counter[str] = Counter()
    directory_rows: list[dict] = []
    largest: list[tuple[int, str, int | None, float, int]] = []
    errors: list[dict] = []
    skipped: list[dict] = []
    counts: Counter[str] = Counter()
    exclude_set = {str(Path(p).resolve()) for p in excludes}
    last_progress = time.monotonic()

    if backing_root is not None:
        backing_root = Path(backing_root).absolute()
        if len(roots) != 1 or Path(roots[0]).stat().st_ino != backing_root.stat().st_ino:
            raise ValueError("encrypted backing root must match the single plaintext root inode")
        if Path(roots[0]).stat().st_dev == backing_root.stat().st_dev:
            raise ValueError("encrypted backing and plaintext roots must be distinct filesystems")
    plaintext_device = Path(roots[0]).stat().st_dev if backing_root is not None else None

    def visit(path: Path, device: int, depth: int = 0, backing: Path | None = None) -> tuple[int, int]:
        nonlocal last_progress
        allocated = apparent = 0
        if str(path) in exclude_set:
            skipped.append({"path": str(path), "reason": "explicit exclusion"})
            return allocated, apparent
        try:
            s = (backing if backing is not None else path).lstat()
            if s.st_dev != device:
                skipped.append({"path": str(path), "reason": "different filesystem"})
                return 0, 0
            if s.st_nlink > 1 and not stat.S_ISDIR(s.st_mode):
                key = s.st_dev, s.st_ino
                if key in seen:
                    counts["duplicate_hardlinks"] += 1
                    return 0, 0
                seen.add(key)
            allocated = s.st_blocks * 512
            apparent = 0 if backing is not None else s.st_size
            categories[category(path, home)] += allocated
            if progress and time.monotonic() - last_progress > 60:
                last_progress = time.monotonic()
                atomic_json(
                    _state_dir() / "audit-progress.json",
                    {
                        "timestamp": stamp(),
                        "complete": False,
                        "current_path": str(path),
                        "counts": dict(counts),
                        "partial_categories": dict(categories),
                    },
                )
                print(f"audit in progress: {counts['files']} files; {path}", file=sys.stderr, flush=True)
            if stat.S_ISDIR(s.st_mode):
                if backing is not None:
                    plain = path.lstat()
                    if plain.st_dev != plaintext_device:
                        skipped.append({"path": str(path), "reason": "different plaintext filesystem"})
                        categories[category(path, home)] -= allocated
                        return 0, 0
                    if plain.st_ino != s.st_ino:
                        raise OSError("plaintext/backing directory inode changed during audit")
                counts["directories"] += 1
                lower: dict[int, Path] = {}
                if backing is not None:
                    with os.scandir(backing) as entries:
                        lower = {e.inode(): Path(e.path) for e in entries}
                with os.scandir(path) as entries:
                    for entry in entries:
                        child_backing = lower.get(entry.inode()) if backing is not None else None
                        if backing is not None and child_backing is None:
                            # Concurrent rename/create or another mount. Do not guess
                            # which encrypted file belongs to a decrypted name.
                            counts["errors"] += 1
                            if len(errors) < 100:
                                errors.append(
                                    {
                                        "path": entry.path,
                                        "error": "no matching backing inode; concurrent change or nested mount",
                                    }
                                )
                            continue
                        a, b = visit(Path(entry.path), device, depth + 1, child_backing)
                        allocated += a
                        apparent += b
                if depth <= 3 or allocated >= 256 * 1024**2:
                    directory_rows.append(
                        {
                            "path": str(path),
                            "allocated": allocated,
                            "apparent": None if backing is not None else apparent,
                            "depth": depth,
                        }
                    )
                if progress and depth == 1:
                    print(f"scanned {path}: {allocated / GIB:.2f} GiB", file=sys.stderr, flush=True)
            elif stat.S_ISREG(s.st_mode):
                counts["files"] += 1
                item = (allocated, str(path), apparent, s.st_mtime, s.st_nlink)
                if len(largest) < 100:
                    heapq.heappush(largest, item)
                elif item > largest[0]:
                    heapq.heapreplace(largest, item)
            else:
                counts["symlinks_and_special"] += 1
            return allocated, apparent
        except OSError as error:
            counts["errors"] += 1
            if len(errors) < 100:
                errors.append({"path": str(path), "error": str(error)})
            return allocated, apparent

    totals = []
    for root in roots:
        root_path = Path(root).resolve()
        device = (backing_root if backing_root is not None else root_path).lstat().st_dev
        a, b = visit(root_path, device, backing=backing_root)
        totals.append({"path": str(root_path), "allocated": a, "apparent": None if backing_root is not None else b})
    if backing_root is not None:
        corrected = []
        for a, p, _, m, n in largest:
            try:
                apparent = Path(p).lstat().st_size
            except OSError:
                apparent = None
            corrected.append((a, p, apparent, m, n))
        largest = corrected
    return {
        "timestamp": stamp(),
        "roots": totals,
        "categories": dict(categories),
        "directories": sorted(directory_rows, key=lambda x: -x["allocated"]),
        "largest_files": [
            {"allocated": a, "path": p, "apparent": b, "mtime": m, "links": n}
            for a, p, b, m, n in sorted(largest, reverse=True)
        ],
        "counts": dict(counts),
        "errors": errors,
        "skipped": skipped,
        "encrypted_backing_root": str(backing_root) if backing_root is not None else None,
        "notes": [
            "Categories are additive; directory rows overlap.",
            (
                "Encrypted backing mode reports exact allocated blocks; aggregate apparent sizes are "
                "unavailable, largest-file apparent sizes are read through plaintext paths."
            ),
            "Live scan is not an atomic snapshot; permissions and concurrent changes are reported.",
            "Separate encrypted/plaintext mounts can refer to the same physical data; never sum them.",
        ],
    }


def memory() -> dict[str, int]:
    result: dict[str, int] = {}
    with Path("/proc/meminfo").open() as stream:
        for line in stream:
            key, rest = line.split(":", 1)
            result[key] = int(rest.split()[0]) * 1024
    return result


def resources() -> dict:
    mem = memory()
    pressure = {}
    for kind in ("cpu", "memory", "io"):
        with suppress(OSError):
            pressure[kind] = Path(f"/proc/pressure/{kind}").read_text().strip()
    return {
        "cpu_threads": os.cpu_count(),
        "load": os.getloadavg(),
        "memory_total": mem["MemTotal"],
        "memory_available": mem["MemAvailable"],
        "swap_total": mem["SwapTotal"],
        "swap_used": mem["SwapTotal"] - mem["SwapFree"],
        "pressure": pressure,
    }


def defaults() -> dict:
    home = _home()
    fs = filesystem(home)
    total = fs["total"] / GIB
    # Allocation envelopes, not quotas or a promise that arbitrary workloads fit.
    # Leave room for the free-space target AND blocks unavailable to this user.
    usable_budget = max(0, fs["total"] * 0.80 - fs["reserved_unavailable"]) / GIB
    factor = min(total / 468, usable_budget / 370)
    base = {
        "os-apps": 35,
        "system-snapshots": 30,
        "swap": 8,
        "project-source-and-data": 55,
        "git-history": 15,
        "project-dependencies": 45,
        "build-artifacts": 20,
        "toolchains": 20,
        "package-caches": 8,
        "other-caches": 5,
        "agent-state": 12,
        "containers": 25,
        "browser-runtimes": 4,
        "application-state": 10,
        "personal-files-and-downloads": 30,
        "system-logs-and-caches": 3,
        "model-weights": 0,
        "virtual-machines": 0,
        "android-sdk-and-emulators": 0,
        "encrypted-overhead-and-other": 45,
    }
    ram = memory()["MemTotal"] / GIB
    cpu = os.cpu_count() or 1
    active_agents = max(1, min(cpu // 2, int(max(1, ram - 6) // 2)))
    return {
        "version": 1,
        "cleanup_enabled": False,
        "cache_retention_days": 30,
        "minimum_available_gib": round(total * 0.20, 1),
        "critical_available_gib": round(total * 0.10, 1),
        "budgets_gib": {k: round(v * factor, 1) for k, v in base.items()},
        "workload": {
            "active_agents": active_agents,
            "parallel_builds": 1,
            "open_lightweight_agents": max(1, min(8, int(max(1, ram - 7) // 2))),
            "build_memory_gib": 4,
            "agent_memory_gib_each": 1.5,
            "minimum_available_ram_gib": 2,
        },
        "audit_roots": [str(home)],
    }


def config() -> dict:
    data = defaults()
    cfg_path = _config_path()
    if cfg_path.exists():
        data.update(json.loads(cfg_path.read_text()))
    if not isinstance(data["cleanup_enabled"], bool):
        raise ValueError("cleanup_enabled must be boolean")
    for key in ("cache_retention_days",):
        if not isinstance(data[key], (int, float)) or data[key] < 1:
            raise ValueError(f"{key} must be at least 1")
    return data


def busy_reasons() -> list[str]:
    r = resources()
    reasons = []
    if r["load"][0] > max(1, (r["cpu_threads"] or 1) * 0.75):
        reasons.append("the CPU is overloaded")
    if r["memory_available"] < max(2 * GIB, r["memory_total"] * 0.15):
        reasons.append("memory is low")
    for kind, resource in (("memory", "memory"), ("io", "the disk")):
        for line in r["pressure"].get(kind, "").splitlines():
            fields = line.split()
            if fields and fields[0] == "full" and float(fields[1].split("=")[1]) > 2:
                reasons.append(f"programs are waiting for {resource}")
    return reasons


def active_cache_users() -> bool:
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid == os.getuid():
                name = (proc / "comm").read_text().strip()
                cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                if name.split()[0] in ACTIVE_TOOLS or any(
                    token in cmd for token in ("npm-cli.js", "pnpm.cjs", "yarn.js", "-m pip ")
                ):
                    return True
        except OSError:
            pass
    return False


def candidate_files(home: Path, days: float, now: float | None = None):
    cutoff = (time.time() if now is None else now) - days * 86400
    for rel in CACHE_PATHS:
        root = home / rel
        # No parent symlinks, even if they point to another disposable tree.
        if any(p.is_symlink() for p in (root, *list(root.parents)[:-1])) or not root.is_dir():
            continue
        for parent, dirs, names in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
            for name in names:
                path = Path(parent) / name
                try:
                    s = path.lstat()
                    if (
                        stat.S_ISREG(s.st_mode)
                        and s.st_uid == os.getuid()
                        and s.st_nlink == 1
                        and max(s.st_atime, s.st_mtime, s.st_ctime) < cutoff
                    ):
                        yield root, path, s
                except OSError:
                    continue


def unlink_checked(path: Path, expected: os.stat_result) -> None:
    """Anchor every directory with O_NOFOLLOW; reject replaced/touched files."""
    parts = path.absolute().parts
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        current = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        attributes = ("st_dev", "st_ino", "st_mtime_ns", "st_ctime_ns", "st_atime_ns", "st_size", "st_nlink")
        if not stat.S_ISREG(current.st_mode) or any(getattr(current, k) != getattr(expected, k) for k in attributes):
            raise RuntimeError("file changed after planning")
        os.unlink(parts[-1], dir_fd=fd)
    finally:
        os.close(fd)


def clean(cfg: dict, apply: bool = False) -> dict:
    result = {
        "timestamp": stamp(),
        "apply": apply,
        "planned_bytes": 0,
        "removed_bytes": 0,
        "files": 0,
        "errors": [],
        "skipped": [],
        "caches": {},
    }
    if apply:
        reasons = busy_reasons()
        if active_cache_users():
            reasons.append("a package manager is running and may use the caches")
        if reasons:
            result["skipped"] = reasons
            return result
    for root, path, s in candidate_files(_home(), cfg["cache_retention_days"]):
        summary = result["caches"].setdefault(str(root), {"files": 0, "planned_bytes": 0, "removed_bytes": 0})
        summary["files"] += 1
        summary["planned_bytes"] += s.st_blocks * 512
        result["planned_bytes"] += s.st_blocks * 512
        result["files"] += 1
        if apply:
            try:
                unlink_checked(path, s)
                result["removed_bytes"] += s.st_blocks * 512
                summary["removed_bytes"] += s.st_blocks * 512
            except (OSError, RuntimeError) as error:
                result["errors"].append({"path": str(path), "error": str(error)})
    return result


def _allocated_dir_bytes(
    root: Path,
    max_entries: int = 50000,
    max_seconds: float = 1.5,
) -> tuple[int, bool]:
    """Sum allocated bytes in a directory without following symlinks or crossing devices."""
    if not root.is_dir() or root.is_symlink():
        return 0, False
    try:
        root_stat = root.lstat()
    except OSError:
        return 0, False
    device = root_stat.st_dev
    total = root_stat.st_blocks * 512
    seen: set[tuple[int, int]] = set()
    entries = 0
    deadline = time.monotonic() + max_seconds
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entries += 1
                    if entries > max_entries or time.monotonic() > deadline:
                        return total, True
                    try:
                        s = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if s.st_dev != device:
                        continue
                    if stat.S_ISDIR(s.st_mode):
                        total += s.st_blocks * 512
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(s.st_mode):
                        if s.st_nlink > 1:
                            key = (s.st_dev, s.st_ino)
                            if key in seen:
                                continue
                            seen.add(key)
                        total += s.st_blocks * 512
        except OSError:
            continue
    return total, False


def _t3_footprint(home: Path, audit: dict | None = None) -> dict:
    """Measure T3 worktree and backup footprints read-only without deleting anything."""
    worktree_dirs = (home / ".t3/worktrees", home / ".t3/userdata/worktrees")
    audit_dirs = {row.get("path"): row.get("allocated", 0) for row in (audit or {}).get("directories", [])}

    worktrees_bytes = 0
    worktrees_truncated = False
    for wt_dir in worktree_dirs:
        if wt_dir.is_dir() and not wt_dir.is_symlink():
            measured, truncated = _allocated_dir_bytes(wt_dir)
            if truncated and str(wt_dir) in audit_dirs:
                measured = max(measured, int(audit_dirs[str(wt_dir)] or 0))
            worktrees_bytes += measured
            worktrees_truncated = worktrees_truncated or truncated

    backups_bytes = 0
    for base in (home / ".t3", home / ".t3/userdata"):
        if not base.is_dir() or base.is_symlink():
            continue
        try:
            with os.scandir(base) as it:
                for entry in it:
                    try:
                        s = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    name = entry.name
                    if stat.S_ISREG(s.st_mode) and (name.endswith(".bak") or ".bak." in name):
                        backups_bytes += s.st_blocks * 512
                    elif stat.S_ISDIR(s.st_mode) and name == "backups":
                        b_size, _ = _allocated_dir_bytes(Path(entry.path))
                        backups_bytes += b_size
        except OSError:
            continue

    return {
        "worktrees_bytes": worktrees_bytes,
        "backups_bytes": backups_bytes,
        "worktrees_truncated": worktrees_truncated,
    }


def check(cfg: dict) -> dict:
    home = _home()
    volumes = [filesystem("/"), filesystem(home)]
    r = resources()
    warnings: list[str] = []
    for volume in {volume["device"]: volume for volume in reversed(volumes)}.values():
        disk = f"the disk at {volume['path']}"
        volume["low"] = volume["available"] < cfg["minimum_available_gib"] * GIB
        if volume["available"] < cfg["critical_available_gib"] * GIB:
            warnings.append(f"{disk} is almost full, with {size(volume['available'])} free. Run: devbox storage clean")
        elif volume["low"]:
            target = f"{cfg['minimum_available_gib']} GiB"
            warnings.append(
                f"{disk} has {size(volume['available'])} free, under the {target} target. Run: devbox storage clean"
            )
        if volume["inodes"] and volume["inodes_used"] / volume["inodes"] > 0.8:
            warnings.append(f"{disk} holds over 80% of the files it can. Run: df -i")
    warnings.extend(busy_reasons())
    snapshot_dir = Path("/timeshift/snapshots")
    snapshot_health: dict = {}
    if snapshot_dir.is_dir():
        try:
            dates = []
            for info in snapshot_dir.glob("*/info.json"):
                data = json.loads(info.read_text())
                dates.append(float(data["created"]))
            snapshot_health = {"count": len(dates), "newest_created": max(dates) if dates else None}
            if not dates or time.time() - max(dates) > 14 * 86400:
                warnings.append("Timeshift made no snapshot in the last 14 days. Run: sudo timeshift --create")
        except (OSError, ValueError, KeyError) as error:
            snapshot_health = {"error": str(error)}
            warnings.append("Timeshift's snapshots could not be read. Run: sudo timeshift --list")
    audit_path = _state_dir() / "latest-audit.json"
    audit = None
    allocations = {}
    audited = None
    if audit_path.exists():
        audit = json.loads(audit_path.read_text())
        allocations = audit.get("categories", {})
        for name, allocated in allocations.items():
            budget = cfg["budgets_gib"].get(name)
            if budget is not None and allocated > budget * GIB:
                warnings.append(f"{name.replace('-', ' ')}: {size(allocated)}, over the {budget} GiB budget")
        measured = audit_path.stat().st_mtime
        audited = dt.datetime.fromtimestamp(measured).astimezone().isoformat()
        age = time.time() - measured
        if age > 8 * 86400:
            warnings.append("disk use was last measured over 8 days ago. Run: devbox storage audit")
    else:
        warnings.append("disk use was never measured. Run: devbox storage audit")

    footprint = _t3_footprint(home, audit)
    worktree_gib = cfg.get("t3_worktree_warning_gib", 10)
    backup_gib = cfg.get("t3_backup_warning_gib", 1)
    if footprint["worktrees_bytes"] > worktree_gib * GIB:
        warnings.append(
            f"T3 worktrees use {size(footprint['worktrees_bytes'])}, over the {worktree_gib} GiB limit; "
            "remove old ones in T3"
        )
    if footprint["backups_bytes"] > backup_gib * GIB:
        warnings.append(
            f"T3 backups use {size(footprint['backups_bytes'])}, over the {backup_gib} GiB limit; remove old ones in T3"
        )

    return {
        "timestamp": stamp(),
        "filesystems": volumes,
        "resources": r,
        "warnings": warnings,
        "cleanup_enabled": cfg["cleanup_enabled"],
        "cached_allocations": allocations,
        "audited": audited,
        "timeshift": snapshot_health,
        "t3_footprint": footprint,
    }


def _apply_profile_to_policy(policy: dict, profile: str | None) -> None:
    if not profile:
        return
    default_workload = defaults()["workload"]
    existing_workload = policy.get("workload")
    if isinstance(existing_workload, dict):
        workload = {**default_workload, **existing_workload}
    else:
        workload = dict(default_workload)
    workload["profile"] = profile
    if profile == "balanced":
        workload["open_lightweight_agents"] = workload["active_agents"]
    policy["workload"] = workload


def install_user_storage(cfg: dict) -> None:
    """Configure ~/.config/dev-storage/config.json safely and install user systemd units."""
    storage_cfg = cfg["storage"]
    cfg_path = _config_path()
    if cfg_path.is_symlink():
        raise RuntimeError("Storage configuration symlink preserved; manage its target explicitly")

    existing: dict = {}
    if cfg_path.exists():
        existing = json.loads(cfg_path.read_text())
        # Disable deletion before any installer/timer activation can trigger overdue maintenance.
        if not storage_cfg["cleanup"]:
            existing["cleanup_enabled"] = False
            atomic_json(cfg_path, existing)

    policy = {**defaults(), **existing}
    # Preserve existing workload keys while updating profile defaults cleanly.
    if isinstance(existing.get("workload"), dict):
        policy["workload"] = dict(existing["workload"])
    _apply_profile_to_policy(policy, storage_cfg.get("profile"))

    budgets = dict(policy.get("budgets_gib") or {})
    budgets.update(storage_cfg.get("budgets_gib") or {})
    policy["budgets_gib"] = budgets
    policy["cleanup_enabled"] = bool(storage_cfg["cleanup"])
    atomic_json(cfg_path, policy)

    unit_src_dir = ROOT / "assets/systemd"
    unit_dst_dir = _xdg_config_home() / "systemd/user"
    unit_dst_dir.mkdir(parents=True, exist_ok=True)
    for unit_name in USER_UNITS:
        src = unit_src_dir / unit_name
        if src.is_file():
            _managed_write_bytes(unit_dst_dir / unit_name, src.read_bytes(), mode=0o644)

    if storage_cfg["timers"]:
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", "--now", *USER_TIMERS)
    else:
        for timer in USER_TIMERS:
            loaded = subprocess.run(
                ["systemctl", "--user", "show", timer, "-p", "LoadState", "--value"],
                capture_output=True,
                text=True,
                check=False,
            )
            if loaded.stdout.strip() == "loaded":
                run("systemctl", "--user", "disable", "--now", timer)


def configure_agent_limits(cfg: dict) -> None:
    """Apply CPU/I/O fairness to T3's native agent slice without altering memory limits."""
    loaded = subprocess.run(
        ["systemctl", "--user", "show", "app-t3code-agents.slice", "-p", "LoadState", "--value"],
        capture_output=True,
        text=True,
        check=False,
    )
    if loaded.stdout.strip() != "loaded":
        raise RuntimeError("Start an agent in T3 first; its native agents slice is required")
    limits = cfg["storage"]["agent_limits"]
    quota = limits["cpu_quota_percent"] or max(1, (os.cpu_count() or 1) - 1) * 100
    run(
        "systemctl",
        "--user",
        "set-property",
        "app-t3code-agents.slice",
        f"CPUQuota={quota}%",
        f"CPUWeight={limits['cpu_weight']}",
        f"IOWeight={limits['io_weight']}",
    )
    print("Agents now share the CPU and disk fairly. Running agents were not restarted.")


def install_system_policy(cfg: dict) -> None:
    """Install optional root storage policy (journald/sysctl/underlay/system-audit/zswap)."""
    storage_cfg = cfg["storage"]
    use_zswap = bool(storage_cfg.get("memory_zswap", False))
    prefix = () if os.geteuid() == 0 else ("sudo",)

    def srun(*args: str) -> subprocess.CompletedProcess:
        return run(*prefix, *args)

    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = f"/var/lib/dev-storage/backups/{timestamp}"

    with tempfile.TemporaryDirectory(prefix="dev-storage-sys-") as tmp:
        stage = Path(tmp)
        (stage / "60-dev-storage.conf").write_text(JOURNALD_CONF)
        (stage / "99-zz-dev-storage.conf").write_text(SYSCTL_CONF)
        (stage / "dev-storage-system-audit.service").write_text(SYSTEM_AUDIT_SERVICE)
        (stage / "dev-storage-system-audit.timer").write_text(SYSTEM_AUDIT_TIMER)

        srun(
            "install",
            "-d",
            "-m",
            "0700",
            "/var/lib/dev-storage",
            "/var/lib/dev-storage/backups",
            backup_dir,
        )
        srun(
            "install",
            "-d",
            "-m",
            "0755",
            "/etc/systemd/journald.conf.d",
            "/etc/sysctl.d",
            "/usr/local/lib/dev-storage",
            "/usr/local/sbin",
            "/etc/systemd/system",
        )
        for existing_path in (
            "/etc/systemd/journald.conf.d/60-dev-storage.conf",
            "/etc/sysctl.d/99-zz-dev-storage.conf",
        ):
            if Path(existing_path).exists():
                srun("cp", "-a", existing_path, f"{backup_dir}/{Path(existing_path).name}")

        srun(
            "install",
            "-m",
            "0644",
            str(stage / "60-dev-storage.conf"),
            "/etc/systemd/journald.conf.d/60-dev-storage.conf",
        )
        srun("install", "-m", "0644", str(stage / "99-zz-dev-storage.conf"), "/etc/sysctl.d/99-zz-dev-storage.conf")
        srun("sysctl", "-p", "/etc/sysctl.d/99-zz-dev-storage.conf")

        srun("install", "-m", "0644", str(Path(__file__).resolve()), "/usr/local/lib/dev-storage/dev_storage_linux.py")
        srun(
            "install",
            "-m",
            "0755",
            str(ROOT / "assets/systemd/dev-storage-underlay"),
            "/usr/local/sbin/dev-storage-underlay",
        )
        srun(
            "install",
            "-m",
            "0644",
            str(stage / "dev-storage-system-audit.service"),
            "/etc/systemd/system/dev-storage-system-audit.service",
        )
        srun(
            "install",
            "-m",
            "0644",
            str(stage / "dev-storage-system-audit.timer"),
            "/etc/systemd/system/dev-storage-system-audit.timer",
        )

        if use_zswap:
            srun(
                "install",
                "-m",
                "0755",
                str(ROOT / "assets/systemd/dev-memory-setup"),
                "/usr/local/sbin/dev-memory-setup",
            )
            srun(
                "install",
                "-m",
                "0644",
                str(ROOT / "assets/systemd/dev-memory-setup.service"),
                "/etc/systemd/system/dev-memory-setup.service",
            )

        srun("systemctl", "daemon-reload")
        srun("systemctl", "enable", "--now", "dev-storage-system-audit.timer")
        if use_zswap:
            srun("systemctl", "enable", "--now", "dev-memory-setup.service")


def verify_storage(cfg: dict, component: str) -> None:
    """Verify the selected storage component without mutating state."""
    if component == "system":
        if not Path("/etc/systemd/system/dev-storage-system-audit.timer").is_file():
            raise RuntimeError("System storage policy is missing")
        if cfg["storage"].get("memory_zswap") and (
            not Path("/usr/local/sbin/dev-memory-setup").is_file()
            or not Path("/etc/systemd/system/dev-memory-setup.service").is_file()
        ):
            raise RuntimeError("Memory zswap policy is missing")
        print("The weekly audit of the whole disk is on.\nRun: systemctl status dev-storage-system-audit.timer")
        return
    if component == "limits":
        run(
            "systemctl",
            "--user",
            "show",
            "app-t3code-agents.slice",
            "-p",
            "CPUQuotaPerSecUSec",
            "-p",
            "CPUWeight",
            "-p",
            "IOWeight",
            "-p",
            "MemoryHigh",
            "-p",
            "MemoryMax",
        )
        return
    if component == "audit":
        if not _config_path().is_file():
            raise RuntimeError("User storage configuration is missing")
        rc = run_cli(["status"])
        if rc not in (0, 1):
            raise RuntimeError("Storage status command failed")
        return
    raise ValueError("Unknown storage component: " + component)


def run_underlay(mountpoint: str, output_path: str, inside_private_namespace: bool = False) -> int:
    """Read-only audit of files hidden below an active mount using a private mount namespace."""
    if os.geteuid() != 0:
        raise ValueError("underlay requires root; run with sudo")
    target = Path(mountpoint).resolve()
    if not target.is_dir() or target == Path("/") or not target.is_mount():
        raise ValueError("choose an existing mountpoint below /")
    if not inside_private_namespace:
        os.execvp(
            "unshare",
            [
                "unshare",
                "--mount",
                "--propagation",
                "private",
                sys.executable,
                str(Path(__file__).resolve()),
                "underlay",
                "--inside-private-namespace",
                str(target),
                output_path,
            ],
        )
    if Path("/proc/self/ns/mnt").readlink() == Path("/proc/1/ns/mnt").readlink():
        raise RuntimeError("refusing to mount in the system mount namespace")
    os.umask(0o077)
    output = Path(output_path).absolute()
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    view = Path(tempfile.mkdtemp(prefix="dev-storage-underlay-", dir="/run"))
    mounted = False
    try:
        subprocess.run(["mount", "--bind", "/", str(view)], check=True)
        mounted = True
        subprocess.run(["mount", "-o", "remount,bind,ro", str(view)], check=True)
        proc = subprocess.run(
            ["du", "-x", "-B1", "--max-depth=3", "--null", str(view / target.relative_to("/"))],
            capture_output=True,
            check=False,
        )
        rows = []
        for record in proc.stdout.split(b"\0"):
            if record:
                size, name = record.split(b"\t", 1)
                rows.append(
                    {
                        "path": "under-mount:" + os.fsdecode(name).removeprefix(str(view)),
                        "allocated": int(size),
                    }
                )
        result = {
            "mountpoint": str(target),
            "read_only_private_namespace": True,
            "rows": sorted(rows, key=lambda r: -r["allocated"]),
            "errors": proc.stderr.decode(errors="replace"),
            "returncode": proc.returncode,
            "notes": [
                "These files are hidden beneath the active mount.",
                "Directory rows overlap. Nothing was deleted.",
            ],
        }
        atomic_json(output, result)
        print(f"Saved {output}. Nothing was changed.")
    finally:
        if mounted:
            subprocess.run(["umount", str(view)], check=True)
        view.rmdir()
    return proc.returncode


def show_check(result: dict) -> None:
    # The root timer runs this file alone, where the package is missing, and never gets here.
    from devbox.startup import show_row

    memory = result["resources"]
    for row in space_row(result["filesystems"]):
        show_row(*row)
    show_row("ok", "memory", f"{size(memory['memory_available'])} available of {size(memory['memory_total'])}")
    for warning in result["warnings"]:
        show_row("warn", "machine", warning)
    if result["audited"]:
        day = dt.datetime.fromisoformat(result["audited"])
        print(f"\nSpace used, measured on {day.day} {day:%b}:")
        for name, allocated in sorted(result["cached_allocations"].items(), key=lambda item: -item[1]):
            if allocated >= GIB:
                print(f"{size(allocated):>10}  {name.replace('-', ' ')}")


def show_clean(result: dict) -> None:
    if result["skipped"]:
        print("Skipped cleaning: " + ", ".join(result["skipped"]) + ".")
    elif not result["files"]:
        print("There are no old cache files to remove.")
    elif result["apply"]:
        print(f"Removed old cache files and freed {size(result['removed_bytes'])}.")
    else:
        freed = size(result["planned_bytes"])
        print(f"{result['files']} old cache files can go, which frees {freed}. Nothing was removed.")
        print("Run: devbox storage clean --apply")
    for error in result.get("errors", []):
        print(f"Kept {error['path']}: {error['error']}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox storage", description="See what fills the disk, and remove old download caches."
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    init = sub.add_parser("init", help="write the settings file, with budgets that suit this disk")
    init.add_argument("--enable-cleanup", action="store_true")
    init.add_argument("--profile", choices=("heavy", "balanced"))
    audit = sub.add_parser("audit", help="measure what uses the space; takes minutes, changes nothing")
    audit.add_argument("--root", action="append", default=[])
    audit.add_argument("--exclude", action="append", default=[])
    audit.add_argument("--output")
    audit.add_argument("--scheduled", action="store_true")
    audit.add_argument(
        "--encrypted-backing-root",
        help="Optional eCryptfs backing directory with matching root inode; omits aggregate apparent sizes",
    )
    for name, about in (
        ("status", "show free space, warnings and what uses the space"),
        ("check", "the same as status, for the hourly timer"),
        ("maintain", "check, and clean if the settings allow it, for the weekly timer"),
        ("clean", "show which old cache files can go; --apply removes them"),
    ):
        command = sub.add_parser(name, help=about)
        command.add_argument("--json", action="store_true", help="print all details, for scripts")
        if name == "clean":
            command.add_argument("--apply", action="store_true", help="remove the files")
    underlay = sub.add_parser("underlay", help="measure files hidden below a mount; changes nothing")
    underlay.add_argument("mountpoint", help="Mounted directory below /, e.g. /home/user")
    underlay.add_argument("output", help="Private JSON output path")
    underlay.add_argument("--inside-private-namespace", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == "underlay":
        return run_underlay(args.mountpoint, args.output, args.inside_private_namespace)
    if args.command == "init":
        cfg = config()
        _apply_profile_to_policy(cfg, args.profile)
        if args.enable_cleanup:
            cfg["cleanup_enabled"] = True
        atomic_json(_config_path(), cfg)
        print(f"Saved {_config_path()}. Cleaning is {'on' if cfg['cleanup_enabled'] else 'off'}.")
        return 0
    cfg = config()
    state = _state_dir()
    if args.command in {"status", "check"}:
        result = check(cfg)
        atomic_json(state / "latest-check.json", result)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            show_check(result)
        return 1 if result["warnings"] else 0
    with lock("audit" if args.command == "audit" else "maintenance"):
        if args.command == "audit":
            latest = state / "latest-audit.json"
            if args.scheduled and latest.exists() and time.time() - latest.stat().st_mtime < 7 * 86400:
                print("Skipped: the last audit is less than 7 days old.")
                return 0
            reasons = busy_reasons() if args.scheduled else []
            if reasons:
                print("Skipped: " + ", ".join(reasons) + ".")
                return 0
            roots = [Path(p).expanduser().absolute() for p in (args.root or cfg["audit_roots"])]
            # Avoid duplicate accounting from explicitly overlapping roots.
            for i, root in enumerate(roots):
                if any(root == other or root in other.parents or other in root.parents for other in roots[i + 1 :]):
                    raise ValueError("audit roots must not overlap")
            home = _home()
            backing = args.encrypted_backing_root or (cfg.get("encrypted_backing_root") if roots == [home] else None)
            result = scan(roots, args.exclude, home=home, progress=True, backing_root=backing)
            result["resources"] = resources()
            result["filesystems"] = [filesystem(p) for p in roots]
            result["budgets_gib"] = cfg["budgets_gib"]
            output = Path(args.output) if args.output else state / "latest-audit.json"
            atomic_json(output, result)
            atomic_json(
                state / "audit-progress.json",
                {
                    "timestamp": stamp(),
                    "complete": True,
                    "output": str(output),
                    "counts": result["counts"],
                },
            )
            errors = result["counts"].get("errors", 0)
            print(f"Saved {output}." + (f" {errors} files could not be read." if errors else ""))
            print("Run: devbox storage status")
            return 1 if errors else 0
        if args.command == "clean":
            result = clean(cfg, args.apply)
        else:
            result = {"check": check(cfg), "timestamp": stamp()}
            result["cleanup"] = (
                clean(cfg, True) if cfg["cleanup_enabled"] else {"skipped": ["it is off in the settings"]}
            )
        atomic_json(state / "latest-maintenance.json", result)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            if "check" in result:
                show_check(result["check"])
                print()
            show_clean(result.get("cleanup", result))
        return 1 if result.get("errors") or result.get("cleanup", {}).get("errors") else 0


def run_cli(argv: list[str] | None = None) -> int:
    """Entrypoint for `devbox storage <subcommand>`."""
    try:
        return main(argv)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"devbox storage: {error}", file=sys.stderr)
        return 2


def entrypoint() -> int:
    return run_cli()


if __name__ == "__main__":
    sys.exit(entrypoint())
