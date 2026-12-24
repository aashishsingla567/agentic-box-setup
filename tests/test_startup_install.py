"""Unit tests for devbox.startup_install manifest-based install, rollback, and symlink safety."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

import devbox.startup as s
import devbox.startup_install as i

ROOT = Path(__file__).resolve().parents[1]


ASSETS_SYSTEMD = ROOT / "assets/systemd"


def completed(code=0, out=""):
    return subprocess.CompletedProcess([], code, out, "")


class InstallerSafety(unittest.TestCase):
    def test_snapshot_roundtrip_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "file"
            p.write_bytes(b"original")
            p.chmod(0o600)
            original = i.snapshot(p)
            i.write(p, b"replacement", 0o644, os.getuid(), os.getgid())
            i.restore(p, original)
            assert p.read_bytes() == b"original"
            assert p.stat().st_mode & 511 == 384

    def test_symlink_destinations_and_parents_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            p.joinpath("real").mkdir()
            p.joinpath("alias").symlink_to(p / "real", target_is_directory=True)
            with pytest.raises(RuntimeError):
                i.write(p / "alias/file", b"no")
            p.joinpath("file").symlink_to(p / "real/target")
            with pytest.raises(RuntimeError):
                i.snapshot(p / "file")
            assert not (p / "real/target").exists()

    def test_atomic_status_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / "status.new").symlink_to(p / "victim")
            with pytest.raises(OSError, match="symbolic links"):
                s.atomic_json(p / "status", {"state": "ready"})
            assert not (p / "victim").exists()

    def test_changed_managed_file_blocks_rollback_before_service_actions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            user = root / "dev"
            user.mkdir()
            managed = root / "managed"
            managed.write_text("newer work")
            manifest = {
                "files": {str(managed): {"installed_sha256": i.digest(b"installed"), "before": None}},
                "markers": {},
            }
            (user / "install-manifest.json").write_text(json.dumps(manifest))
            with patch.object(i, "BASE", root), patch.object(i, "command") as cmd:
                with pytest.raises(RuntimeError):
                    i.uninstall("dev")
                cmd.assert_not_called()
            assert managed.read_text() == "newer work"


class RollbackRoundtrip(unittest.TestCase):
    def test_restores_marker_and_files_without_stopping_apps(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / "dev"
            state.mkdir()
            original = root / "existing"
            original.write_text("before")
            previous = i.snapshot(original)
            original.write_text("installed")
            new = root / "added"
            new.write_text("installed-new")
            marker = root / "auto-umount"
            marker.write_bytes(b"")
            old_marker = i.snapshot(marker)
            marker.unlink()
            manifest = {
                "files": {
                    str(original): {"before": previous, "installed_sha256": i.digest(original.read_bytes())},
                    str(new): {"before": None, "installed_sha256": i.digest(new.read_bytes())},
                },
                "markers": {str(marker): old_marker},
            }
            (state / "install-manifest.json").write_text(json.dumps(manifest))
            account = NS(pw_uid=os.getuid())
            with (
                patch.object(i, "BASE", root),
                patch.object(i, "command", return_value=completed()) as cmd,
                patch.object(i.pwd, "getpwnam", return_value=account),
                patch.object(i.os, "fchown"),
            ):
                i.uninstall("dev")
                calls = [" ".join(c.args) for c in cmd.call_args_list]
                assert not any("restart" in c or "stop t3code" in c or "stop cli-proxy" in c for c in calls)
            assert original.read_text() == "before"
            assert not new.exists()
            assert marker.is_file()
            assert not (state / "install-manifest.json").exists()


class ScopedInstaller(unittest.TestCase):
    def test_ssh_then_home_then_workspace_preserves_original_backups(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            home = root / "home/dev"
            home.mkdir(parents=True)
            (root / "system/etc/ssh").mkdir(parents=True)
            metadata = root / "system/home/.ecryptfs/dev/.ecryptfs"
            metadata.mkdir(parents=True)
            (metadata / "Private.mnt").write_text(str(home))
            (metadata / "auto-umount").write_bytes(b"original-marker")
            (home / ".ssh").mkdir()
            (home / ".ssh/authorized_keys").write_text("restrict ssh-ed25519 fixture comment\n")
            account = NS(pw_dir=str(home), pw_uid=os.getuid() or 1000, pw_gid=os.getgid())
            runtime = NS(
                REQUIRED=("cli-proxy-api.service", "t3code.service"),
                OPTIONAL=s.OPTIONAL,
                inspect_home=lambda _cfg: {"verified": True},
                mount_entries=lambda: [],
            )
            fake_spec = NS(loader=NS(exec_module=lambda _module: None))
            calls = []
            fail = {"daemon": False, "monitor_active": False, "final_save": False}
            restart_polls = []

            def cmd(*args: str, **_options):
                calls.append(args)
                if args[-1] == "daemon-reload" and fail["daemon"]:
                    fail["daemon"] = False
                    raise RuntimeError("injected daemon reload failure")
                if args[-2:] == ("restart", "agentic-startup@dev.service"):
                    restart_polls.append(json.loads((root / "config/dev.json").read_text())["poll_interval"])
                output = ""
                if "is-active" in args:
                    output = (
                        "active"
                        if args[-1] == "ssh.service"
                        or (fail["monitor_active"] and args[-1] == "agentic-startup@dev.service")
                        else "inactive"
                    )
                if "is-enabled" in args:
                    output = "disabled"
                if "-T" in args:
                    output = "authorizedkeysfile /etc/ssh/authorized_keys/%u .ssh/authorized_keys\n"
                if "prefs" in args:
                    output = "{}"
                if "systemd-escape" in args[0]:
                    output = "home-dev.mount"
                return subprocess.CompletedProcess(args, 0, output, "")

            def path(*args):
                value = Path(*args)
                if any(
                    str(value) == prefix or str(value).startswith(prefix + "/")
                    for prefix in ("/etc", "/usr/local", "/home/.ecryptfs")
                ):
                    return root / "system" / str(value).lstrip("/")
                return value

            for name in ("BASE", "CONFIG", "LIB"):
                stack.enter_context(patch.object(i, name, root / name.lower()))
            stack.enter_context(patch.object(i, "Path", path))
            stack.enter_context(patch.object(i, "command", side_effect=cmd))
            stack.enter_context(patch.object(i.pwd, "getpwnam", return_value=account))
            stack.enter_context(patch.object(i.importlib.util, "spec_from_file_location", return_value=fake_spec))
            stack.enter_context(patch.object(i.importlib.util, "module_from_spec", return_value=runtime))
            stack.enter_context(patch.object(i.os, "chown"))
            stack.enter_context(patch.object(i.os, "fchown"))
            original_chmod = Path.chmod

            def chmod(p, mode, *args, **kwargs):
                return original_chmod(p, 0o755 if "/locked-homes/" in str(p) else mode, *args, **kwargs)

            stack.enter_context(patch.object(Path, "chmod", chmod))

            options = {"components": ["ssh"], "home_policy": "ecryptfs"}
            i.install(ASSETS_SYSTEMD, "dev", options)
            assert (metadata / "auto-umount").exists()
            assert not (home / ".config/systemd/user/agentic-workspace.target").exists()
            assert not any("enable-linger" in call for call in calls)
            assert not any("start" in call and call[-1] == "agentic-startup@dev.service" for call in calls)
            key = path("/etc/ssh/authorized_keys/dev")
            assert key.read_text() == "restrict ssh-ed25519 fixture comment\n"

            manifest_path = root / "base/dev/install-manifest.json"
            original = json.loads(manifest_path.read_text())

            i.install(ASSETS_SYSTEMD, "dev", {"components": ["home"], "home_policy": "ecryptfs"})
            assert not (metadata / "auto-umount").exists()
            assert json.loads((root / "config/dev.json").read_text())["components"] == ["home", "ssh"]

            before = manifest_path.read_bytes()
            fail["daemon"] = True
            with pytest.raises(RuntimeError, match="injected"):
                i.install(ASSETS_SYSTEMD, "dev", {"components": ["home"], "home_policy": "ecryptfs"})
            assert not (metadata / "auto-umount").exists()
            assert manifest_path.read_bytes() == before

            fail["monitor_active"] = True
            save_manifest = i.save_manifest

            def fail_after_restart(p, manifest):
                if p == manifest_path and restart_polls == [40]:
                    raise RuntimeError("injected final manifest failure")
                return save_manifest(p, manifest)

            with (
                patch.object(i, "save_manifest", side_effect=fail_after_restart),
                pytest.raises(RuntimeError, match="final manifest"),
            ):
                i.install(
                    ASSETS_SYSTEMD, "dev", {"components": ["home"], "home_policy": "ecryptfs", "poll_interval": 40}
                )
            assert restart_polls == [40, 15]
            assert manifest_path.read_bytes() == before
            assert not (metadata / "auto-umount").exists()

            fail["monitor_active"] = False
            with pytest.raises(RuntimeError, match="application unit missing"):
                i.install(ASSETS_SYSTEMD, "dev", {"components": ["workspace"], "home_policy": "ecryptfs"})
            assert manifest_path.read_bytes() == before

            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            for name in (*runtime.REQUIRED, "tailnet-renew.timer", "tailnet-renew.service"):
                (units / name).write_text("[Service]\nExecStart=/bin/true\n")
            (home / ".local/bin").mkdir(parents=True)
            (home / ".local/bin/cli-proxy-api").write_text("fixture")
            (home / ".config/environment.d").mkdir()
            (home / ".config/environment.d/cliproxy.conf").write_text("fixture")

            i.install(ASSETS_SYSTEMD, "dev", {"components": ["workspace"], "home_policy": "ecryptfs"})
            final = json.loads(manifest_path.read_text())
            for name, row in original["files"].items():
                assert final["files"][name]["before"] == row["before"]
            assert final["markers"][str(metadata / "auto-umount")]["data"] == "b3JpZ2luYWwtbWFya2Vy"
            assert not any(call[-1] in runtime.REQUIRED and "restart" in call for call in calls)

            assert (root / "lib/devbox-startup.py").is_file()
            assert (root / "lib/devbox-startup-install.py").is_file()
            assert "/usr/local/libexec/devbox-startup.py" in path("/usr/local/bin/agentic-startup").read_text()
            assert (
                "ExecCondition=/usr/bin/python3 /usr/local/libexec/devbox-startup.py check-home --user dev"
                in (units / "t3code.service.d/agentic-home.conf").read_text()
            )
            assert (
                "ExecCondition=/usr/bin/python3 /usr/local/libexec/devbox-startup.py check-home --user dev"
                in (units / "tailnet-renew.service.d/agentic-home.conf").read_text()
            )

    def test_standalone_execution_help_and_startup_script_flag(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "devbox/startup_install.py"), "--help"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "--source" in proc.stdout
        assert "--startup-script" in proc.stdout
        resolved = i.resolve_startup_script(ASSETS_SYSTEMD, ROOT / "devbox/startup.py")
        assert resolved == ROOT / "devbox/startup.py"


if __name__ == "__main__":
    unittest.main()
