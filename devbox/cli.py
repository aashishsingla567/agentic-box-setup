"""Top-level unified CLI router for `devbox` and compatibility shims."""

from __future__ import annotations

import sys

from devbox import __version__, health, hooks, panel, proxy, run, setup, startup, storage, tailnet

HELP_TEXT = """\
usage: devbox <command> [args...]

Unified CLI for provisioning, resuming, cleaning, and maintaining a remote agentic Linux devbox.

Lifecycle & Health:
  up          Unlock home (if locked), start workspace target, wait for proxy/T3, recover failed timers
  status      Show unified readiness, tailnet expiry, proxy/T3 status, storage warnings, and timers
  health      Readiness probe (`--proxy-ready`, `--wait`, `--json`) for systemd & checks
  doctor      Diagnose setup drift/failures and run safe fixes (`--fix`, `--t3`)

Subsystems:
  setup       Provision/configure machine (`--wizard`, `--profile`, `--plan`, `--apply`, `--only`)
  startup     Low-level mount-safe startup (`status`, `unlock`, `start`, `check-home`, `guard`, `monitor`)
  tailnet     Tailnet status & headless OIDC renewal (`status`, `seed`, `renew`, `install-renew`)
  proxy       CLIProxyAPI operations (`status`, `update`, `rank`, `agy`, `ready`)
  storage     Linux storage accounting & safe maintenance (`status`, `check`, `audit`, `clean`, `maintain`)
  run         Resource-bounded execution (`heavy [--light]`, `build`, `agent`)
  awake       Prevent idle/lid sleep (`[--on|--off|<cmd...>]`, wraps `systemd-inhibit`)
  alert       Emit bounded desktop notification for agent blockers
  hooks       Install/verify optional Claude preflight/rewrite hooks
  panel       Launch Rig Panel GUI or print `--status`
"""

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
    "panel": lambda argv: panel.run_cli(argv),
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
        print(f"devbox: unknown command: {cmd}", file=sys.stderr)
        print(HELP_TEXT, file=sys.stderr)
        return 2
    return handler(rest)
