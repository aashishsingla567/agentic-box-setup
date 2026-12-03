"""Rig Panel installation, verification, and CLI/GUI delegation."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from devbox.config import ROOT, load_config, managed_write

ASSETS_DIR = ROOT / "assets/rig_panel"


def _check_panel_dependencies() -> None:
    missing: list[str] = []
    if not shutil.which("gnome-terminal"):
        missing.append("gnome-terminal")
    probe = subprocess.run(
        [sys.executable, "-c", "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')"],
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        missing.append("python3-gi/gir1.2-gtk-4.0/gir1.2-adw-1")
    if missing:
        raise RuntimeError(
            "Missing rig-panel dependencies ("
            + ", ".join(missing)
            + "); install with: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gnome-terminal"
        )


def configure_panel(cfg: dict | None = None) -> None:
    """Install rig-panel CLI, GTK4/libadwaita GUI, icon, and desktop entry."""
    _ = cfg
    _check_panel_dependencies()
    home = Path.home()

    bin_src = ASSETS_DIR / "bin/rig-panel"
    gui_src = ASSETS_DIR / "gui/rig-panel-gui"
    icon_src = ASSETS_DIR / "icons/rig-panel.svg"
    desktop_src = ASSETS_DIR / "desktop/rig-panel.desktop"
    for src in (bin_src, gui_src, icon_src, desktop_src):
        if not src.is_file():
            raise RuntimeError(f"Missing rig-panel asset: {src}")

    bin_dest = home / ".local/bin/rig-panel"
    if bin_dest.is_symlink() and bin_dest.resolve() in {
        (ROOT / "bin/devbox").resolve(),
        (home / ".local/bin/devbox").resolve(),
    }:
        bin_dest.unlink()

    managed_write(bin_dest, bin_src.read_bytes(), 0o755)
    managed_write(home / ".local/bin/rig-panel-gui", gui_src.read_bytes(), 0o755)

    icon_dest = home / ".local/share/icons/hicolor/scalable/apps/rig-panel.svg"
    managed_write(icon_dest, icon_src.read_bytes(), 0o644)

    desktop_text = re.sub(
        r"^Icon=.*$",
        f"Icon={icon_dest}",
        desktop_src.read_text(),
        flags=re.MULTILINE,
    )
    app_dir = home / ".local/share/applications"
    managed_write(app_dir / "rig-panel.desktop", desktop_text.encode(), 0o755)

    if shutil.which("update-desktop-database"):
        subprocess.run(
            ["update-desktop-database", str(app_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    print("rig-panel installed — find 'Rig Panel' in Settings, or run: rig-panel")


def verify_panel(cfg: dict | None = None) -> None:
    """Verify rig-panel CLI and GUI executables are installed."""
    _ = cfg
    home = Path.home()
    if not (home / ".local/bin/rig-panel").is_file() or not (home / ".local/bin/rig-panel-gui").is_file():
        raise RuntimeError("rig-panel missing")
    print("rig-panel installed")


def _panel_executables(home: Path) -> tuple[Path, Path]:
    installed_bin = home / ".local/bin/rig-panel"
    installed_gui = home / ".local/bin/rig-panel-gui"
    bin_path = installed_bin if installed_bin.is_file() and not installed_bin.is_symlink() else ASSETS_DIR / "bin/rig-panel"
    gui_path = installed_gui if installed_gui.is_file() and not installed_gui.is_symlink() else ASSETS_DIR / "gui/rig-panel-gui"
    return bin_path, gui_path


def run_cli(argv: list[str] | None = None) -> int:
    """Dispatch ``devbox panel`` commands to rig-panel or configure/verify helpers."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    home = Path.home()
    bin_path, gui_path = _panel_executables(home)

    if args_list and args_list[0] in ("install", "configure"):
        configure_panel(load_config())
        return 0
    if args_list and args_list[0] == "verify":
        verify_panel(load_config())
        return 0

    env = os.environ.copy()
    env["PATH"] = f"{ASSETS_DIR / 'bin'}:{ASSETS_DIR / 'gui'}:{env.get('PATH', '')}"

    if args_list and args_list[0] == "gui":
        if not gui_path.is_file():
            raise RuntimeError(f"Missing rig-panel-gui: {gui_path}")
        return subprocess.run([sys.executable, str(gui_path), *args_list[1:]], env=env, check=False).returncode

    mapped = {
        "status": "--status",
        "on": "--on",
        "off": "--off",
    }
    forwarded = [mapped[args_list[0]], *args_list[1:]] if args_list and args_list[0] in mapped else args_list
    if not bin_path.is_file():
        raise RuntimeError(f"Missing rig-panel script: {bin_path}")
    return subprocess.run(["bash", str(bin_path), *forwarded], env=env, check=False).returncode


if __name__ == "__main__":
    sys.exit(run_cli())
