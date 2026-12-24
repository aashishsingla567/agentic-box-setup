"""Top-level unified CLI router for `devbox` and compatibility shims."""

from __future__ import annotations

import difflib
import sys

from devbox import __version__, health, hooks, proxy, run, setup, startup, storage, tailnet

HELP_TEXT = """\
usage: devbox <command> [options]

Look after this machine and the coding agents on it.

Every day
  status     is everything running?
  doctor     what is wrong? --fix repairs what is safe to repair
  up         start everything after a reboot
  awake      keep the machine awake: --on, --off, or only while a command runs
  run        run a big command without slowing down the rest

One part at a time
  proxy      the model proxy: status, update, rank accounts
  storage    the disk: status, audit, clean
  tailnet    Tailscale: status, renew the key
  startup    what starts at boot: status, start, unlock

Setting up
  setup      install and configure: --plan shows the steps, --apply does them
  hooks      the Claude hooks: install, verify

For scripts
  health     exit with 0 once the proxy, T3 and Tailscale work: --wait, --proxy-ready
  alert      tell you on the desktop that an agent needs you

Options: devbox <command> --help. For scripts, most reports take --json.\
"""

# These show their status if you name no subcommand.
GROUPS = ("proxy", "startup", "storage", "tailnet")

COMMANDS = {
    "up": lambda argv: startup.run_cli(["up", *argv]),
    "status": lambda argv: health.status_cli(argv),
    "health": lambda argv: health.health_cli(argv),
    "doctor": lambda argv: health.doctor_cli(argv),
    "setup": lambda argv: setup.run_cli(argv),
    "startup": lambda argv: startup.run_cli(argv),
    "storage": lambda argv: storage.run_cli(argv),
    "tailnet": lambda argv: tailnet.run_cli(argv),
    "proxy": lambda argv: proxy.run_cli(argv),
    "run": lambda argv: run.run_cli(argv),
    "awake": lambda argv: run.awake_cli(argv),
    "alert": lambda argv: hooks.run_cli(["alert", *argv]),
    "hooks": lambda argv: hooks.run_cli(["hooks", *argv]),
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(HELP_TEXT)
        return 0
    if args[0] in ("-V", "--version"):
        print(f"devbox {__version__}")
        return 0
    cmd, rest = args[0], args[1:]
    handler = COMMANDS.get(cmd)
    if handler is None:
        close = difflib.get_close_matches(cmd, COMMANDS, n=1)
        suggestion = f" Did you mean `{close[0]}`?" if close else ""
        print(f"devbox: there is no command `{cmd}`.{suggestion}\nRun: devbox --help", file=sys.stderr)
        return 2
    if not rest and cmd in GROUPS:
        rest = ["status"]
    return handler(rest)
