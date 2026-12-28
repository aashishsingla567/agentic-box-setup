# tailnet-renew

Standalone Bun + TypeScript package that keeps a Tailscale/Headscale node authenticated over Google OIDC using a dedicated headed (offscreen on macOS) Brave profile.

No account emails, org domains, hostnames, or credentials are stored in this repo.

## Requirements

- **Bun `1.4.3+`** (Bun `1.3.x` emits `'response'` instead of `'upgrade'` for HTTP 101 in `node:http.request`, which hangs `playwright-core`'s `connectOverCDP` client).
- **Brave Browser** installed.
- **Tailscale** CLI (or macOS Tailscale app).

## Setup (any machine)

```bash
cd tailnet-renew
bun install
bun run setup
```

`bun run setup` will:
1. Verify your Bun version (`>= 1.4.3`).
2. Prompt for your Google account email, renewal threshold (default `30h`), and Brave profile name, and write them to `~/.config/devbox/tailnet.env` (mode `600`).
3. Optionally prompt (hidden input) for your Google password and base32 TOTP setup key, validate the base32 key, and write them to `~/.config/tailnet-renew/{password,totp-secret}` (mode `600`).
4. Install and load the scheduler pointing at your exact `bun` binary:
   - **macOS:** `~/Library/LaunchAgents/dev.agentic-box.tailnet-renew.plist` (every 3h + at load).
   - **Linux:** `~/.config/systemd/user/tailnet-renew.{service,timer}` (every 3h + persistent).

Flags:
- `--skip-creds` — configure env and scheduler without prompting for credentials.
- `--skip-service` — write config/creds without installing launchd/systemd units.

## Seeding & Running

```bash
bun run seed       # copy your Google session from everyday Brave into ./profile
bun run renew      # check key expiry and renew if within threshold
bun run typecheck  # tsc --noEmit
```

Force a renewal immediately:

```bash
FORCE=1 bun run renew
```

## Configuration

Read from environment variables first, then `~/.config/devbox/tailnet.env` (and legacy `~/.config/tailnet-renew.env`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `TAILNET_ACCOUNT` | *(required)* | Google account email used for OIDC login |
| `TAILNET_RENEW_WITHIN_HOURS` | `30` | Renew when fewer than this many hours remain |
| `TAILNET_CREDS_DIR` | `~/.config/tailnet-renew` | Directory containing mode-`600` `password` and `totp-secret` |
| `TAILNET_LAUNCHD_LABEL` | `dev.agentic-box.tailnet-renew` | macOS LaunchAgent label |
| `BRAVE_BIN` | platform default | Path to Brave executable |
| `BRAVE_PROFILE` | `Default` | Everyday Brave profile name for `seed.ts` |
| `BRAVE_USER_DATA` | platform default | Everyday Brave user-data directory |
| `TAILSCALE_BIN` | platform default | Path to `tailscale` executable |
