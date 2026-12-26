#!/usr/bin/env bash
# Restore a devbox migration backup from Google Drive onto a fresh t3os machine.
#
# Usage:
#   ./migration/t3os-restore.sh --remote gdrive:devbox-migration-YYYY-MM-DD [--core-only | --all] [--dry-run]
#
# Prerequisites:
#   - Run as your regular user on the fresh t3os machine (username matching the backed-up user is recommended).
#   - rclone will be installed to ~/.local/bin if missing.
#   - If the rclone remote is not configured yet, the script will guide you through connecting it.
set -euo pipefail

REMOTE_DIR=""
MODE="all"
DRY_RUN=0
STAGE_DIR="${HOME}/.cache/devbox-restore-staging"
SOURCE_USER=""

usage() {
  cat <<'EOF'
Usage: t3os-restore.sh --remote <rclone-remote:folder> [options]

Options:
  --remote <remote:path>   Required. Example: gdrive:devbox-migration-2026-12-26
  --core-only              Restore only core agentic stack (01, 02, 03, 08) for fast bring-up
  --all                    Restore all archives including projects & worktrees (default)
  --source-user <name>     Original Linux username if different from current $USER
  --stage-dir <path>       Temporary staging directory (default: ~/.cache/devbox-restore-staging)
  --dry-run                Download MANIFEST.txt & SHA256SUMS and print planned actions only
  -h, --help               Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --remote)
      REMOTE_DIR="${2:-}"
      shift 2
      ;;
    --core-only)
      MODE="core"
      shift
      ;;
    --all)
      MODE="all"
      shift
      ;;
    --source-user)
      SOURCE_USER="${2:-}"
      shift 2
      ;;
    --stage-dir)
      STAGE_DIR="${2:-}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ -z "${REMOTE_DIR}" ]; then
  echo "Error: --remote is required (e.g. --remote gdrive:devbox-migration-2026-12-26)" >&2
  usage >&2
  exit 1
fi

REMOTE_NAME="${REMOTE_DIR%%:*}"
CURRENT_USER="$(id -un)"
CURRENT_GROUP="$(id -gn)"
mkdir -p "${HOME}/.local/bin" "${STAGE_DIR}"
export PATH="${HOME}/.local/bin:${PATH}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

ensure_tools() {
  if ! command -v zstd >/dev/null 2>&1 || ! command -v sqlite3 >/dev/null 2>&1 || ! command -v unzip >/dev/null 2>&1; then
    log "Installing missing packages (zstd, sqlite3, unzip, curl)..."
    sudo apt-get update -qq
    sudo apt-get install -y -qq zstd sqlite3 unzip curl
  fi

  if ! command -v rclone >/dev/null 2>&1; then
    log "Installing rclone to ${HOME}/.local/bin/rclone..."
    local tmpdir
    tmpdir="$(mktemp -d)"
    trap 'rm -rf "${tmpdir}"' RETURN
    curl -fsSL -o "${tmpdir}/rclone.zip" "https://downloads.rclone.org/rclone-current-linux-amd64.zip"
    unzip -q "${tmpdir}/rclone.zip" -d "${tmpdir}"
    install -m 755 "${tmpdir}"/rclone-*-linux-amd64/rclone "${HOME}/.local/bin/rclone"
  fi
}

ensure_rclone_remote() {
  if ! rclone listremotes 2>/dev/null | grep -qx "${REMOTE_NAME}:"; then
    cat <<EOF

rclone remote '${REMOTE_NAME}:' is not configured yet.
To authorize Google Drive on this headless machine:
  1. On a machine with a browser, run:  rclone authorize "drive"
  2. Sign in to your Google account and copy the JSON token between ---> and <---
  3. On this machine, run:
       rclone config create ${REMOTE_NAME} drive scope=drive token='<PASTE_JSON_TOKEN>' config_is_local=false --non-interactive
  4. Re-run this script.
EOF
    exit 1
  fi
}

download_and_verify() {
  local name="$1"
  local dest="${STAGE_DIR}/${name}"
  local expected_sha actual_sha

  expected_sha="$(awk -v f="${name}" '$2 == f {print $1}' "${STAGE_DIR}/SHA256SUMS")"
  if [ -z "${expected_sha}" ]; then
    log "SKIP ${name} (not listed in SHA256SUMS)"
    return 1
  fi

  if [ -f "${dest}" ]; then
    actual_sha="$(sha256sum "${dest}" | awk '{print $1}')"
    if [ "${actual_sha}" = "${expected_sha}" ]; then
      log "CACHED ${name} (SHA256 matches)"
      return 0
    fi
    rm -f "${dest}"
  fi

  log "DOWNLOADING ${name}..."
  rclone copyto "${REMOTE_DIR}/${name}" "${dest}" \
    --drive-chunk-size 128M \
    --retries 5 \
    --low-level-retries 10 \
    --stats 30s \
    --stats-one-line

  log "VERIFYING SHA256 for ${name}..."
  actual_sha="$(sha256sum "${dest}" | awk '{print $1}')"
  if [ "${actual_sha}" != "${expected_sha}" ]; then
    log "ERROR: SHA256 mismatch for ${name}! expected=${expected_sha} actual=${actual_sha}"
    return 2
  fi
  log "VERIFIED ${name}"
  return 0
}

extract_archive() {
  local name="$1"
  local target="$2"
  local archive="${STAGE_DIR}/${name}"
  log "EXTRACTING ${name} -> ${target}"
  zstd -dc "${archive}" | tar -xf - -C "${target}"
  rm -f "${archive}"
}

extract_archive_sudo() {
  local name="$1"
  local target="$2"
  local archive="${STAGE_DIR}/${name}"
  log "EXTRACTING (sudo) ${name} -> ${target}"
  zstd -dc "${archive}" | sudo tar -xf - -C "${target}"
  rm -f "${archive}"
}

ensure_tools
ensure_rclone_remote

log "Fetching MANIFEST.txt and SHA256SUMS from ${REMOTE_DIR}..."
rclone copyto "${REMOTE_DIR}/MANIFEST.txt" "${STAGE_DIR}/MANIFEST.txt"
rclone copyto "${REMOTE_DIR}/SHA256SUMS" "${STAGE_DIR}/SHA256SUMS"

cat "${STAGE_DIR}/MANIFEST.txt"
echo ""

if [ -z "${SOURCE_USER}" ]; then
  SOURCE_USER="$(awk '/^User:/ {print $2}' "${STAGE_DIR}/MANIFEST.txt" || true)"
  SOURCE_USER="${SOURCE_USER:-${CURRENT_USER}}"
fi

if [ "${MODE}" = "core" ]; then
  ARCHIVES=(
    "01-credentials-and-auth.tar.zst"
    "02-agent-configs-and-skills.tar.zst"
    "03-t3-userdata.tar.zst"
    "08-system-config-snapshot.tar.zst"
  )
else
  ARCHIVES=(
    "01-credentials-and-auth.tar.zst"
    "02-agent-configs-and-skills.tar.zst"
    "03-t3-userdata.tar.zst"
    "04-development-and-projects.tar.zst"
    "05-srv-projects.tar.zst"
    "06-t3-worktrees.tar.zst"
    "07-home-personal-and-misc.tar.zst"
    "08-system-config-snapshot.tar.zst"
  )
fi

if [ "${DRY_RUN}" -eq 1 ]; then
  log "DRY RUN — would restore (${MODE} mode, source user=${SOURCE_USER}, current user=${CURRENT_USER}):"
  printf '  - %s\n' "${ARCHIVES[@]}"
  exit 0
fi

# Ensure /srv/<user> exists
sudo mkdir -p "/srv/${CURRENT_USER}"
sudo chown "${CURRENT_USER}:${CURRENT_GROUP}" "/srv/${CURRENT_USER}"

for name in "${ARCHIVES[@]}"; do
  if ! download_and_verify "${name}"; then
    continue
  fi

  case "${name}" in
    01-credentials-and-auth.tar.zst|02-agent-configs-and-skills.tar.zst|07-home-personal-and-misc.tar.zst)
      extract_archive "${name}" "${HOME}"
      ;;
    03-t3-userdata.tar.zst)
      extract_archive "${name}" "${HOME}"
      if [ -f "${HOME}/t3-sqlite-consistent/statev2.sqlite" ]; then
        mkdir -p "${HOME}/.t3/userdata"
        mv -f "${HOME}/t3-sqlite-consistent/statev2.sqlite" "${HOME}/.t3/userdata/statev2.sqlite"
        rmdir "${HOME}/t3-sqlite-consistent" 2>/dev/null || true
        log "Running SQLite integrity check on restored statev2.sqlite..."
        sqlite3 "${HOME}/.t3/userdata/statev2.sqlite" "PRAGMA quick_check;"
      fi
      ;;
    04-development-and-projects.tar.zst)
      # Contains home project directories (plus any optional root-level directories)
      local_tmp="${STAGE_DIR}/dev-extract"
      rm -rf "${local_tmp}"
      mkdir -p "${local_tmp}"
      extract_archive "${name}" "${local_tmp}"
      shopt -s dotglob nullglob
      for item in "${local_tmp}"/*; do
        base="$(basename "${item}")"
        if [ -n "${EXTRA_ROOT_NAMES:-}" ] && [[ " ${EXTRA_ROOT_NAMES} " == *" ${base} "* ]]; then
          sudo rm -rf "/${base}"
          sudo mv "${item}" "/${base}"
          sudo chown -R "${CURRENT_USER}:${CURRENT_GROUP}" "/${base}"
        else
          cp -a "${item}" "${HOME}/${base}"
        fi
      done
      shopt -u dotglob nullglob
      rm -rf "${local_tmp}"
      ;;
    05-srv-projects.tar.zst|06-t3-worktrees.tar.zst)
      extract_archive "${name}" "/srv/${CURRENT_USER}"
      ;;
    08-system-config-snapshot.tar.zst)
      mkdir -p "${HOME}/restored-system-snapshot"
      extract_archive "${name}" "${HOME}/restored-system-snapshot"
      log "System config snapshot extracted to ${HOME}/restored-system-snapshot for review (not auto-overwriting t3os /etc)."
      ;;
  esac
done

# Fix symlink for ~/.t3/worktrees -> /srv/<user>/t3-worktrees
if [ -d "/srv/${CURRENT_USER}/t3-worktrees" ]; then
  if [ -L "${HOME}/.t3/worktrees" ] || [ ! -e "${HOME}/.t3/worktrees" ]; then
    ln -sfn "/srv/${CURRENT_USER}/t3-worktrees" "${HOME}/.t3/worktrees"
  fi
fi

# Fix strict permissions on sensitive directories
[ -d "${HOME}/.ssh" ] && chmod 700 "${HOME}/.ssh" && chmod 600 "${HOME}/.ssh"/id_* 2>/dev/null || true
[ -d "${HOME}/.gnupg" ] && chmod 700 "${HOME}/.gnupg"
[ -d "${HOME}/.config/rclone" ] && chmod 700 "${HOME}/.config/rclone" && chmod 600 "${HOME}/.config/rclone/rclone.conf" 2>/dev/null || true
[ -d "${HOME}/.config/cli-proxy-api" ] && chmod 700 "${HOME}/.config/cli-proxy-api/auths" 2>/dev/null || true

# Clean up Mint-only eCryptfs home-guard drop-ins so user services start cleanly on t3os
if [ -d "${HOME}/.config/systemd/user" ]; then
  log "Removing legacy Mint eCryptfs drop-ins (agentic-home.conf) from user systemd units..."
  find "${HOME}/.config/systemd/user" -name 'agentic-home.conf' -delete

  if [ "${SOURCE_USER}" != "${CURRENT_USER}" ]; then
    log "Rewriting /home/${SOURCE_USER} -> ${HOME} in user systemd units..."
    find "${HOME}/.config/systemd/user" -type f \( -name '*.service' -o -name '*.conf' -o -name '*.socket' \) \
      -exec sed -i "s|/home/${SOURCE_USER}|${HOME}|g" {} +
  fi
fi

# Enable lingering and start core services (CLIProxyAPI first, then T3 Code)
log "Enabling systemd user lingering and starting core agent services..."
sudo loginctl enable-linger "${CURRENT_USER}" || true
systemctl --user daemon-reload || true

if [ -f "${HOME}/.config/systemd/user/cli-proxy-api.service" ]; then
  systemctl --user enable --now cli-proxy-api.service || true
  sleep 2
  systemctl --user is-active cli-proxy-api.service && log "cli-proxy-api.service is ACTIVE" || log "WARN: cli-proxy-api.service did not start cleanly — check 'journalctl --user -u cli-proxy-api.service'"
fi

if [ -f "${HOME}/.config/systemd/user/t3code.service" ]; then
  systemctl --user enable --now t3code.service || true
  sleep 3
  systemctl --user is-active t3code.service && log "t3code.service is ACTIVE" || log "WARN: t3code.service did not start cleanly — check 'journalctl --user -u t3code.service'"
fi

cat <<EOF

=== RESTORE COMPLETE ===
Mode: ${MODE}
Source backup: ${REMOTE_DIR}

Next checks:
  1. systemctl --user status cli-proxy-api.service t3code.service
  2. Verify CLIProxyAPI: ss -tlnp | grep 8317
  3. Verify T3 Code:     ss -tlnp | grep 3773
  4. Review ~/restored-system-snapshot for any optional /usr/local/bin or tailscale settings.
  5. If you ran with --core-only, re-run with --all to restore projects & worktrees.
EOF
