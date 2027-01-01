# agentic-box-setup (`devbox`)

Unified CLI and declarative provisioning for a remote Linux agentic devbox. One repository owns machine setup, boot/unlock recovery, Tailnet OIDC renewal, proxy ops, storage accounting, bounded execution, and long-term health checks while delegating application features to the underlying OSS tools (`t3`, `tailscale`, `cli-proxy-api`, `systemd`).

See [what it manages](docs/CAPABILITIES.md), [configuration and scopes](docs/CONFIGURATION.md), the [OS-to-ready runbook](docs/NEW-MACHINE.md), and the [setup/boot diagram](docs/SETUP-FLOW.html).

## Quickstart

```bash
git clone https://github.com/aashishsingla567/agentic-box-setup.git
cd agentic-box-setup
./install.sh --wizard --output machine.local.json
./install.sh --config machine.local.json --plan
./install.sh --config machine.local.json --apply
```

Once applied, `devbox` (plus compatibility shims `agentic-startup`, `dev-storage`, `agentic-health`, `sleepless`, `heavy`, `devbox-run`, `agentic-alert`) is installed in `~/.local/bin`, `/usr/local/bin/agentic-startup` is installed as the pre-unlock wrapper, and `claude-cloud` is installed in `~/.local/bin`.

## Daily Operations & Post-Reboot Resume

```bash
devbox status          # is everything running?
devbox doctor          # only what is wrong
devbox doctor --fix    # start failed services again where that is safe
devbox up              # start everything after a reboot
devbox storage         # free space, and what uses the rest
devbox --help          # the other commands
```

Each line of a report says `ok`, `warn` or `FAIL`. A problem comes with the command to run, if there is one:

```console
$ devbox status
ok    proxy      ready, 45 models
FAIL  t3         does not answer on port 3773
                 Run: systemctl --user restart t3code
ok    tailscale  online, key valid for 45 h
warn  machine    memory is low

NOT READY: 1 failed, 1 to look at
```

Scripts can add `--json` to `status`, `doctor`, `health`, `storage status`, `startup status`, `proxy status` and `tailnet status`. Services wait for `devbox health`, which exits with 0 once everything works.

> Note: On a locked eCryptfs home, `~/.local/bin/devbox` resides inside `$HOME`, so run `/usr/local/bin/agentic-startup unlock` (or `/usr/local/bin/agentic-startup up`) first after a reboot.

## Is the machine ready?

```console
$ devbox-health
ok    t3         answers
ok    proxy      57 models
ok    accounts   with quota: claude 2/3, codex 1/1
ok    tailscale  online, key valid for 45 h
FAIL  services   dev-storage-check.timer will not run again
...

NOT READY: 1 failed, 0 to look at
```

It runs 13 checks at once: T3, the proxy, account quotas, Tailscale, GitHub sign-in, the Git SSH key, tools, services and timers, start at boot, disk, memory, heat, and power. It has no options, and changes nothing. It exits with 1 if a check fails.

It is written in [Rattle](https://github.com/anthropics/rattle), a research preview. The build skips Rattle's proofs, so its tests are what vouch for it. T3 waits at boot for `devbox health --proxy-ready`, which stays in Python so that a start never depends on Rattle.

```bash
sudo apt install bubblewrap gcc curl
health/build.sh ~/.local/bin/devbox-health   # the first build downloads 112 MB
```

## Claude Code cloud sessions

`claude-cloud` lists, reads and messages Claude Code cloud sessions from a terminal. It also runs on macOS. It has its own sign-in, so it does not change your main Claude Code setup.

```bash
claude-cloud login               # once
claude-cloud list
claude-cloud pending             # what waits for you, and the page to answer it on
claude-cloud read <session-id> --last 5
claude-cloud send <session-id> "message"
claude-cloud wait <session-id>   # ends when the session stops working
```

`wait` exits with 0 when the session is done, 3 when it waits for your permission, and 4 after `--timeout` seconds. After a `send`, add `--after` with the time of the message, because the session can still have its old status. After the first check, `wait` goes on when a check fails, up to 5 times in a row.

You answer a permission prompt on the session's page. Claude Code does not let a program answer it, and a message does not answer it. `send` warns you when a prompt is open.

Only `send` uses a documented Claude Code command. A Claude Code update may break the others.

## Subsystems

| Command | Purpose | Delegates to OSS |
| --- | --- | --- |
| `devbox setup` | Layered config (`--profile`, `--config`, `--set`, `--only`, `--plan`, `--apply`) | `apt`, `npm`, upstream installers |
| `devbox startup` | Mount-safe guard, root-backed SSH keys, eCryptfs unlock, user-manager monitor | `ecryptfs-mount-private`, `sshd`, `systemd` |
| `devbox tailnet` | Node status, expiry check, optional headless OIDC renewal (`seed`, `renew`) | `tailscaled`, `tailscale` |
| `devbox proxy` | Loopback `cli-proxy-api` setup, idle-safe self-update, account reset ranking, `agy` launcher | `cli-proxy-api`, `t3 service` |
| `devbox storage` | Deep read-only accounting, adaptive budgets, pressure-gated safe cache cleanup, underlay audit, zswap/sysctl | `systemd-journald` |
| `devbox run` | `heavy [--light]` flock serializer, `build` / `agent` cgroup slice runners | `systemd-run --user --scope` |
| `devbox awake` | On-demand or persistent 24/7 lid-closed mode (`--on`, `--off`, `[cmd...]`) | `systemd-inhibit`, `logind`, `gsettings` |
| `devbox hooks` / `alert` | Optional Claude preflight/rewrite hooks and bounded desktop blocker alerts | `notify-send`, Claude Code hooks |

## Development

Install [uv](https://docs.astral.sh/uv/), and then run what CI runs:

```bash
uv run ruff check && uv run ruff format --check && uv run pyright
health/build.sh && uv run pytest
```

Write the test first. Run it and see it fail for the reason you expect, and then change the code. A test drives a command or a public function and checks what a user would see. Fix what a tool reports instead of ignoring it.

The code that runs on the box uses only Python 3.10's standard library, since it runs before anything is installed. To add a check to `devbox-health`, add a test to `tests/test_health_cli.py` and an entry to `health/src/checks.rt`.

## Boundaries & Safety

- **No heroics:** `t3` owns T3 server updates (`t3 update`), Connect (`t3 connect`), database repair (`t3 doctor`), and T3 worktrees; `devbox storage` warns on large T3 footprints without touching worktrees or databases.
- **Public-repo safe:** Zero hardcoded hostnames, org domains, emails, or credentials. Private overrides (`*.local.json`, `.env`, `~/.config/devbox/tailnet.env`) stay local.
- **Root startup isolation:** System boot services execute root-owned `/usr/local/libexec/devbox-startup.py` (Python stdlib only), never user-writable `~/.local/bin`.
- **Conservative defaults:** Automated storage cleanup, persistent power overrides, headless OIDC renewal, proxy auto-update, and hooks start disabled until opted in.
