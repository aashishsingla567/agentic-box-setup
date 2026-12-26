# Migrating a Devbox to a New Machine (t3os)

This runbook moves your full agentic devbox (CLIProxyAPI, T3 Code + SQLite history, Claude, Codex, Antigravity, skills, worktrees, and repos) onto a fresh **t3os** install using Google Drive (`rclone`) and this repository.

## 1. Before wiping the old machine

Run a final delta refresh right before shutting down the old machine. It pauses `t3code.service` briefly, takes a clean SQLite `VACUUM INTO` snapshot, refreshes `01`–`03` on Google Drive, updates `SHA256SUMS` and `MANIFEST.txt`, and restarts `t3code.service`:

```bash
cd ~/agentic-box-setup
./migration/t3os-backup.sh --remote gdrive:devbox-migration-YYYY-MM-DD --delta
```

If you also changed repos or worktrees since your initial full backup, use `--delta-all` instead of `--delta`.

## 2. Installing t3os on the new machine

Follow the official [t3os playbook](https://github.com/pingdotgg/t3os).

> **Important:** Create the Linux user with the **same username** as your old machine (check `User:` in `MANIFEST.txt`). Keeping `/home/<user>` and `/srv/<user>` identical preserves every Git worktree `.git` pointer, systemd path, and T3 Code SQLite project path 1:1.

## 3. Restoring everything on the new machine

SSH into the new t3os box as your regular user, clone this repo, authorize `rclone`, and run the restore script:

```bash
git clone https://github.com/aashishsingla567/agentic-box-setup.git ~/agentic-box-setup
cd ~/agentic-box-setup

# Step 1: Fast bring-up (installs Node/pnpm/bun/uv/gh, restores CLIProxyAPI, T3 Code, Claude, Codex, Antigravity)
./migration/t3os-restore.sh --remote gdrive:devbox-migration-YYYY-MM-DD --core-only

# Step 2: Restore all development repos, /srv projects, 67 worktrees, and personal files
# Set EXTRA_ROOT_NAMES if you backed up any top-level directories outside $HOME (space-separated)
./migration/t3os-restore.sh --remote gdrive:devbox-migration-YYYY-MM-DD --all
```

If `rclone` isn't authorized yet, the script installs `rclone` and prints the exact 3-line `rclone authorize "drive"` command.

### What `t3os-restore.sh` handles automatically
- Installs missing base tools (`zstd`, `sqlite3`, `unzip`, `curl`, `jq`, `ripgrep`, `fzf`, `zsh`, `rclone`).
- Installs matching dev runtimes recorded in `MANIFEST.txt` (`nvm` + Node, `pnpm`, `bun`, `uv`, `gh`) and symlinks `/usr/local/bin/{node,npm,npx}`.
- Verifies every archive's `SHA256` against `SHA256SUMS` before extracting.
- Restores `statev2.sqlite` from the consistent `VACUUM INTO` snapshot and runs `PRAGMA quick_check`.
- Recreates the `~/.t3/worktrees -> /srv/<user>/t3-worktrees` symlink.
- Strips legacy Mint eCryptfs drop-ins (`agentic-home.conf`) so user systemd services start cleanly on t3os.
- Enables user lingering (`loginctl enable-linger`) and starts `cli-proxy-api.service`, `t3code.service`, and helper timers.
- Reads your Tailscale control server URL from `MANIFEST.txt` (kept private on Google Drive, never in git). Pass `--enroll-tailscale` to enroll automatically, or run the printed `sudo tailscale up --login-server=...` command.

## 4. Verify the new machine

Run the built-in health check anytime:

```bash
./migration/t3os-restore.sh --verify-only
```

Then reinstall project dependencies (`pnpm install`) in any active worktrees as you open them (`node_modules` and caches are excluded from backups by design).
