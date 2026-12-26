"""Provisioning runner, base package/Node setup, and unified `devbox setup` CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import urllib.request
from pathlib import Path

from devbox import config as cfg_mod
from devbox import hooks, proxy, storage, tailnet
from devbox import run as run_mod

TOOLS_BIN = {
    "opencode": "opencode",
    "codex": "codex",
    "claude-code": "claude",
    "cursor": "agent",
    "antigravity": "agy",
    "t3code": "t3",
    "tailscale": "tailscale",
}

SHIM_NAMES = (
    "dev-storage",
    "agentic-health",
    "sleepless",
    "heavy",
    "devbox-run",
    "agentic-alert",
)


def install_devbox_shims(home: Path | None = None, include_shims: bool = True) -> Path:
    """Install `~/.local/bin/devbox` and thin symlinks pointing to it."""
    home = Path.home() if home is None else home
    local_bin = home / ".local/bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    target = cfg_mod.ROOT / "bin/devbox"
    devbox_bin = local_bin / "devbox"

    if devbox_bin.is_symlink():
        if devbox_bin.resolve() != target.resolve():
            raise RuntimeError(f"Refusing to overwrite unmanaged symlink {devbox_bin}")
    elif devbox_bin.exists():
        marker = b"# devbox-managed-launcher"
        content = devbox_bin.read_bytes()
        if marker not in content:
            raise RuntimeError(f"Refusing to overwrite unmanaged {devbox_bin}")
    tmp = local_bin / f".devbox.new.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    tmp.replace(devbox_bin)

    if include_shims:
        cloud_bin = cfg_mod.ROOT / "bin/claude-cloud"
        managed_targets = {target.resolve(), cloud_bin.resolve()}
        for name, source in [*((name, devbox_bin) for name in SHIM_NAMES), ("claude-cloud", cloud_bin)]:
            link = local_bin / name
            if link.is_symlink():
                if link.resolve() not in managed_targets:
                    continue
            elif link.exists():
                continue
            tmp_link = local_bin / f".{name}.new.{os.getpid()}"
            tmp_link.unlink(missing_ok=True)
            tmp_link.symlink_to(source)
            tmp_link.replace(link)
    return devbox_bin


def install_base_packages(cfg: dict) -> None:
    packages = ["ca-certificates", "curl", "git", "xz-utils", "tar", "python3", "openssh-client"]
    if "startup" in cfg["packages"]:
        packages += ["openssh-server", "keyutils", "libpam-systemd"]
        if cfg["startup"]["home_policy"] != "mounted" and platform.machine() == "x86_64":
            packages += ["ecryptfs-utils"]
    if cfg["network"].get("oidc_renew"):
        packages += ["xvfb", "libnotify-bin"]
    cfg_mod.run("sudo", "apt-get", "update")
    cfg_mod.run("sudo", "apt-get", "install", "-y", *packages)


def install_node(cfg: dict) -> None:
    version = cfg["base"]["node_version"]
    major = int(version.split(".")[0])
    if major < 22:
        raise RuntimeError("Use Node 22.16+ or 24.10+")
    folder = "latest-v" + version + ".x" if "." not in version else "v" + version
    arch = {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}[platform.machine()]
    base = "https://nodejs.org/dist/" + folder + "/"
    sums = urllib.request.urlopen(base + "SHASUMS256.txt", timeout=30).read().decode()
    matches = [
        line.split() for line in sums.splitlines() if re.search(r"node-v[0-9.]+-linux-" + arch + r"\.tar\.xz$", line)
    ]
    if len(matches) != 1:
        raise RuntimeError("Cannot identify Node release")
    checksum, name = matches[0]
    release = name.split("-linux-")[0]
    store = Path.home() / ".local/share/agentic-box/node"
    destination = store / release
    if destination.exists() and not (destination / ".agentic-complete").is_file():
        raise RuntimeError("Unmanaged or incomplete Node directory preserved; inspect it before retrying")
    if not destination.exists():
        store.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="agentic-node-") as tmp:
            archive = Path(tmp) / name
            cfg_mod.download(base + name, archive)
            if hashlib.sha256(archive.read_bytes()).hexdigest() != checksum:
                raise RuntimeError("Node checksum mismatch")
            with tempfile.TemporaryDirectory(prefix=".install-", dir=store) as staged:
                cfg_mod.run("tar", "-xJf", str(archive), "--strip-components=1", "--no-same-owner", "-C", staged)
                Path(staged, ".agentic-complete").write_text(checksum + "\n")
                Path(staged).rename(destination)
    current = store / "current"
    if current.exists() and not current.is_symlink():
        raise RuntimeError("Existing Node current path preserved")
    link = store / "current.new"
    link.unlink(missing_ok=True)
    link.symlink_to(destination)
    link.replace(current)

    env_path = Path.home() / ".config/agentic-box/env.sh"
    body = ('export PATH="' + str(current / "bin") + ':$HOME/.local/bin:$HOME/.opencode/bin:$PATH"\n').encode()
    cfg_mod.managed_write(env_path, body, 0o644)
    line = '[ ! -r "$HOME/.config/agentic-box/env.sh" ] || . "$HOME/.config/agentic-box/env.sh"'
    for profile_name in (".profile", ".zprofile"):
        path = Path.home() / profile_name
        if path.is_symlink():
            raise RuntimeError("Shell profile symlink preserved; source ~/.config/agentic-box/env.sh manually")
        old = path.read_text() if path.exists() else ""
        if line not in old:
            with path.open("a") as out:
                out.write("\n# agentic-box managed PATH\n" + line + "\n")
    print("Node is installed. Open a new terminal to use it.")


def verify_tool(component: str) -> None:
    cmd = TOOLS_BIN[component]
    if not shutil.which(cmd):
        raise RuntimeError("Missing command: " + cmd)
    print(component + ": installed")


def _configure_startup_transaction(cfg: dict, components: list[str], runner=subprocess.run) -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    options: dict = {"components": components, "home_policy": cfg["startup"]["home_policy"]}
    if set(components) & {"home", "workspace"}:
        options["keep_unlocked"] = cfg["startup"]["keep_unlocked"]
        options["poll_interval"] = cfg["startup"]["poll_interval"]
    if set(components) & {"workspace", "health"}:
        options["health_interval"] = cfg["startup"]["health_interval"]
        options.update({key: cfg["runtime"][key] for key in ("proxy_port", "t3_port")})
    if "ssh" in components:
        options["authorized_keys"] = str(Path(cfg["startup"]["authorized_keys"]).expanduser().absolute())
    argv = [
        "sudo",
        "/usr/bin/python3",
        str(cfg_mod.ROOT / "devbox/startup_install.py"),
        "--source",
        str(cfg_mod.ROOT / "assets/systemd"),
        "--startup-script",
        str(cfg_mod.ROOT / "devbox/startup.py"),
        "--user",
        user,
        "--options-json",
        json.dumps(options),
    ]
    res = runner(argv, check=False)
    if res.returncode:
        raise RuntimeError("startup.configure failed; remaining steps were not run")


def _verify_startup() -> None:
    p = subprocess.run(["/usr/local/bin/agentic-startup", "status", "--json"], capture_output=True, text=True)
    if not p.stdout:
        raise RuntimeError("Startup not configured; run its configure stage first")
    status = json.loads(p.stdout)
    if p.returncode not in (0, 1) or status.get("state") not in ("locked", "starting", "ready", "degraded"):
        raise RuntimeError("Startup verification failed")
    print("Startup: " + status["state"])


def execute_step(step: dict, cfg: dict, env: dict[str, str], runner=subprocess.run) -> None:
    p, c, stage = step["package"], step["component"], step["stage"]
    step_env = env.copy()
    if not (p == "dev-tools" and c == "tailscale" and stage == "install"):
        step_env.pop("TAILSCALE_AUTHKEY", None)

    if p == "dev-tools":
        if stage == "install":
            argv = ["bash", str(cfg_mod.ROOT / "assets/tools" / f"{c}.sh")]
            result = runner(argv, env=step_env, cwd=cfg_mod.ROOT, check=False)
            if result.returncode:
                raise RuntimeError(f"{p}.{c} {stage} failed; remaining steps were not run")
            if c == "tailscale" and cfg["network"].get("oidc_renew"):
                tailnet.install_oidc_renew(cfg)
            return
        verify_tool(c)
        return

    if p == "base":
        if c == "packages":
            install_base_packages(cfg)
        elif c == "node":
            install_node(cfg)
        return

    if p == "runtime":
        if stage == "install" and c == "proxy":
            proxy.install_proxy(cfg)
        elif stage == "configure":
            (proxy.configure_proxy if c == "proxy" else proxy.configure_t3)(cfg)
        elif stage == "verify":
            proxy.verify(c)
        return

    if p == "storage":
        if stage == "verify":
            storage.verify_storage(cfg, c)
        elif c == "audit":
            storage.install_user_storage(cfg)
        elif c == "limits":
            storage.configure_agent_limits(cfg)
        elif c == "system":
            storage.install_system_policy(cfg)
        return

    if p == "sleepless":
        if stage == "verify":
            run_mod.verify_sleepless(cfg)
        else:
            run_mod.configure_sleepless(cfg, c)
        return

    if p == "hooks":
        if stage == "verify":
            hooks.verify_hooks(cfg)
        else:
            hooks.configure_hooks(cfg)
        return

    if p == "startup":
        if stage == "verify":
            _verify_startup()
        else:
            raw = step_env.get("AGENTIC_STARTUP_COMPONENTS", c)
            _configure_startup_transaction(cfg, raw.split(","), runner=runner)
        return

    raise ValueError("Unsupported step: " + repr(step))


def execute_steps(steps: list[dict], cfg: dict, env: dict[str, str], runner=subprocess.run) -> None:
    handled: set[str] = set()
    for step in steps:
        if step["package"] == "startup":
            if step["stage"] in handled:
                continue
            handled.add(step["stage"])
            step_env = env.copy()
            step_env["AGENTIC_STARTUP_COMPONENTS"] = ",".join(
                s["component"] for s in steps if s["package"] == "startup" and s["stage"] == "configure"
            )
            execute_step(step, cfg, step_env, runner)
        else:
            execute_step(step, cfg, env, runner)


def wizard(output: str | Path) -> None:
    if not sys.stdin.isatty():
        raise ValueError("--wizard requires an interactive terminal")

    def choose(prompt: str, choices: list[str], default: str) -> str:
        print(prompt + " [" + "/".join(choices) + "]")
        value = input("> ").strip() or default
        if value not in choices:
            raise ValueError("Invalid choice")
        return value

    target = choose("Target operating system", list(cfg_mod.OS_CHOICES), "linuxmint")
    profile = choose("Machine profile", list(cfg_mod.PROFILES), "headless-heavy")
    cfg = json.loads((cfg_mod.ROOT / "config/profiles" / f"{profile}.json").read_text())
    cfg.setdefault("machine", {})["os"] = target
    selected = input("Packages (comma separated; blank keeps profile): ").strip()
    if selected:
        cfg["packages"] = selected.split(",")
    cfg_mod.validate(cfg_mod.merge(cfg_mod.DEFAULTS, cfg))
    saved = cfg_mod.save_config(output, cfg)
    print(f"Saved {saved}. Nothing was installed.\nRun: devbox setup --config {saved} --plan")


def print_os_guide(cfg: dict) -> None:
    target = cfg["machine"]["os"]
    if target == "auto":
        print("Supported OS choices:")
        for key, (label, url) in cfg_mod.OS_CHOICES.items():
            print(f"  {key}: {label} ({url})")
        return
    label, url = cfg_mod.OS_CHOICES[target]
    print(f"OS handoff for {label}: {url}")
    print("1. Flash ISO, install OS with openssh-server / systemd, and log in as your non-root user.")
    print("2. Clone agentic-box-setup, review config, and run `devbox setup --apply`.")


def list_catalog() -> None:
    print("Profiles: " + ", ".join(cfg_mod.PROFILES))
    print("Packages and components:")
    for pkg, comps in cfg_mod.COMPONENTS.items():
        print(f"  {pkg}: {', '.join(comps)}")


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devbox setup",
        description="Install and configure this machine. Without --apply, this only shows the plan.",
    )
    parser.add_argument("--config", action="append", default=[])
    parser.add_argument("--profile", choices=list(cfg_mod.PROFILES))
    parser.add_argument("--set", dest="overrides", action="append", default=[])
    parser.add_argument("--only", help="comma-separated packages or package.component selectors")
    parser.add_argument("--tools", help="shorthand for --only dev-tools.TOOL,...")
    parser.add_argument("--stage", choices=["all", "install", "configure", "verify"], default="all")
    parser.add_argument("--plan", action="store_true", help="show the steps and change nothing (the default)")
    parser.add_argument("--apply", action="store_true", help="do the steps")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--show-config", action="store_true")
    parser.add_argument("--list", action="store_true", help="list the profiles and packages")
    parser.add_argument("--wizard", action="store_true", help="ask questions and save a settings file")
    parser.add_argument("--output", default="machine.local.json")
    parser.add_argument("--os-guide", action="store_true")
    parser.add_argument("--no-shims", action="store_true", help="do not create compatibility symlinks in ~/.local/bin")
    args = parser.parse_args(argv)

    if args.plan and args.apply:
        parser.error("--plan and --apply are mutually exclusive")
    if args.only and args.tools:
        parser.error("--only and --tools are mutually exclusive")
    if args.list:
        list_catalog()
        return 0
    if args.wizard:
        try:
            wizard(args.output)
            return 0
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2

    try:
        cfg = cfg_mod.load_config(args.profile, args.config, args.overrides)
    except (OSError, ValueError, KeyError):
        # Never echo raw `--set` values on validation error (may contain test sentinels/secrets).
        print("A setting is wrong. Check the file you gave with --config, and each --set.", file=sys.stderr)
        return 2

    if args.os_guide:
        print_os_guide(cfg)
        return 0
    if args.show_config:
        print(json.dumps(cfg, indent=2))
        return 0

    only = args.only
    if args.tools:
        only = ",".join("dev-tools." + t.strip() for t in args.tools.split(",") if t.strip())

    try:
        result = cfg_mod.plan(cfg, only=only, stage=args.stage)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not args.apply:
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"The plan for {result['os']} on {result['architecture']}:\n")
            stages: dict[str, list[str]] = {}
            for step in result["steps"]:
                stages.setdefault(step["stage"], []).append(f"{step['package']}.{step['component']}")
            for stage, components in stages.items():
                first, rest = f"  {stage:<9}  ", " " * 13
                print(
                    textwrap.fill(
                        ", ".join(components), 100, initial_indent=first, subsequent_indent=rest, break_on_hyphens=False
                    )
                )
            if not result["errors"]:
                print("\nNothing was changed.\nRun: devbox setup --apply, with the same options")
            for err in result["errors"]:
                print("Error: " + err, file=sys.stderr)
        return 1 if result["errors"] else 0

    if result["errors"]:
        for err in result["errors"]:
            print("Error: " + err, file=sys.stderr)
        return 1

    try:
        install_devbox_shims(include_shims=not args.no_shims)
        env = cfg_mod.environment(cfg)
        execute_steps(result["steps"], cfg, env)
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0
