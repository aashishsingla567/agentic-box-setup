#!/usr/bin/env bash
# Back up a Linux devbox into decrypted, zstd-compressed, SHA256-verified archives on Google Drive.
#
# Usage:
#   ./migration/t3os-backup.sh [--remote gdrive:devbox-migration-YYYY-MM-DD] [--delta | --delta-all]
#
# Modes:
#   (default)    Resumable full backup (skips archives already uploaded & recorded in SHA256SUMS)
#   --delta      Pre-wipe final freeze: briefly stops t3code.service, force-refreshes 01, 02, 03, restarts t3code
#   --delta-all  Pre-wipe full refresh: briefly stops t3code.service, force-refreshes 01-06 + 08, restarts t3code
set -euo pipefail

BACKUP_DATE="$(date '+%Y-%m-%d')"
REMOTE_DIR="gdrive:devbox-migration-${BACKUP_DATE}"
STAGE_DIR="${HOME}/.cache/devbox-backup-staging"
MODE="full"

while [ $# -gt 0 ]; do
  case "$1" in
    --remote)
      REMOTE_DIR="${2:-}"
      shift 2
      ;;
    --stage-dir)
      STAGE_DIR="${2:-}"
      shift 2
      ;;
    --delta)
      MODE="delta"
      shift
      ;;
    --delta-all)
      MODE="delta-all"
      shift
      ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *)
      echo "Usage: $0 [--remote gdrive:devbox-migration-YYYY-MM-DD] [--stage-dir PATH] [--delta|--delta-all]" >&2
      exit 1
      ;;
  esac
done

CURRENT_USER="$(id -un)"
STATE_DIR="${STAGE_DIR}/state"
SUMS_FILE="${STATE_DIR}/SHA256SUMS"
MANIFEST_FILE="${STATE_DIR}/MANIFEST.txt"
LOG_FILE="${STATE_DIR}/backup.log"
T3_WAS_ACTIVE=0

mkdir -p "${STAGE_DIR}" "${STATE_DIR}"
touch "${SUMS_FILE}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "${LOG_FILE}"
}

cleanup() {
  if [ "${T3_WAS_ACTIVE}" -eq 1 ]; then
    log "Restarting t3code.service..."
    systemctl --user start t3code.service 2>/dev/null || true
    T3_WAS_ACTIVE=0
  fi
}
trap cleanup EXIT

COMMON_EXCLUDES=(
  --exclude='node_modules'
  --exclude='.next'
  --exclude='.turbo'
  --exclude='.pytest_cache'
  --exclude='.mypy_cache'
  --exclude='.ruff_cache'
  --exclude='__pycache__'
  --exclude='.pnpm-store'
  --exclude='pnpm-store'
  --exclude='.gradle'
  --exclude='.venv'
  --exclude='.nx/cache'
  --exclude='*/Cache'
  --exclude='*/Code Cache'
  --exclude='*/GPUCache'
  --exclude='*/ShaderCache'
  --exclude='*/Service Worker/CacheStorage'
  --exclude='*/GrShaderCache'
  --exclude='*/GraphiteDawnCache'
)

tar_and_upload() {
  local name="$1"
  local force="${FORCE_REBUILD:-0}"
  shift
  local archive="${STAGE_DIR}/${name}"

  if [ "${force}" -ne 1 ] && grep -q "  ${name}\$" "${SUMS_FILE}" 2>/dev/null; then
    local remote_size
    remote_size="$(rclone size "${REMOTE_DIR}/${name}" --json 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("bytes",0))' 2>/dev/null || echo 0)"
    if [ "${remote_size}" -gt 0 ]; then
      log "SKIP ${name} (already uploaded & recorded, ${remote_size} bytes)"
      return 0
    fi
  fi

  log "=== BUILDING ${name} ==="
  rm -f "${archive}"

  set +e
  ionice -c3 nice -n 19 tar --ignore-failed-read --warning=no-file-changed --warning=no-file-removed -cf - "$@" \
    | ionice -c3 nice -n 19 zstd -T1 -3 -q -o "${archive}"
  local ps=("${PIPESTATUS[@]}")
  set -e
  local tar_rc="${ps[0]}"
  local zstd_rc="${ps[1]}"

  if [ "${zstd_rc}" -ne 0 ]; then
    log "ERROR: zstd failed (${zstd_rc}) for ${name}"
    return 1
  fi
  if [ "${tar_rc}" -gt 1 ]; then
    log "ERROR: tar failed (${tar_rc}) for ${name}"
    return 1
  fi

  local size_bytes size_human sha rsize
  size_bytes="$(stat -c '%s' "${archive}")"
  size_human="$(numfmt --to=iec-i --suffix=B "${size_bytes}")"
  sha="$(sha256sum "${archive}" | awk '{print $1}')"
  log "BUILT ${name} (${size_human}) sha256=${sha}"

  rclone copyto "${archive}" "${REMOTE_DIR}/${name}" \
    --drive-chunk-size 128M \
    --retries 5 \
    --low-level-retries 10 \
    --stats 30s \
    --stats-one-line \
    --log-level NOTICE 2>&1 | tee -a "${LOG_FILE}"

  rsize="$(rclone lsf --format s "${REMOTE_DIR}/${name}" 2>/dev/null | tr -d '[:space:]')"
  if [ "${rsize}" != "${size_bytes}" ]; then
    log "ERROR: size mismatch for ${name}: local=${size_bytes} remote=${rsize}"
    return 1
  fi

  grep -v "  ${name}\$" "${SUMS_FILE}" > "${SUMS_FILE}.tmp" || true
  printf '%s  %s\n' "${sha}" "${name}" >> "${SUMS_FILE}.tmp"
  mv "${SUMS_FILE}.tmp" "${SUMS_FILE}"
  rm -f "${archive}"
  log "DONE ${name} (${size_human}, verified remote size ${rsize} bytes)"
}

# Detect Tailscale control URL (stored only in private Drive MANIFEST.txt, never in git)
TAILSCALE_CONTROL_URL=""
if command -v tailscale >/dev/null 2>&1; then
  TAILSCALE_CONTROL_URL="$(tailscale debug prefs 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("ControlURL",""))' 2>/dev/null || true)"
fi

{
  echo "Devbox Migration Backup Manifest"
  echo "Date: $(date -Is)"
  echo "Mode: ${MODE}"
  echo "Host: $(hostname)"
  echo "User: ${CURRENT_USER} (uid=$(id -u), gid=$(id -g))"
  echo "OS: $(grep PRETTY_NAME /etc/os-release | cut -d= -f2-)"
  echo "Remote: ${REMOTE_DIR}"
  echo "Encryption: None (decrypted .tar.zst archives)"
  echo "NodeVersion: $(node -v 2>/dev/null || echo none)"
  echo "PnpmVersion: $(pnpm -v 2>/dev/null || echo none)"
  echo "BunVersion: $(bun -v 2>/dev/null || echo none)"
  echo "GoVersion: $(go version 2>/dev/null | awk '{print $3}' || echo none)"
  echo "TailscaleControlURL: ${TAILSCALE_CONTROL_URL:-default}"
} > "${MANIFEST_FILE}"

# In delta modes, pull existing SHA256SUMS from Drive first and briefly freeze T3 Code
if [ "${MODE}" = "delta" ] || [ "${MODE}" = "delta-all" ]; then
  rclone copyto "${REMOTE_DIR}/SHA256SUMS" "${SUMS_FILE}" 2>/dev/null || true
  if systemctl --user is-active --quiet t3code.service 2>/dev/null; then
    log "Pausing t3code.service for clean pre-wipe snapshot..."
    systemctl --user stop t3code.service
    T3_WAS_ACTIVE=1
  fi
  FORCE_REBUILD=1
fi

rclone mkdir "${REMOTE_DIR}"

EXISTING_01=()
for p in .ssh .gnupg .aws .config/gh .config/rclone .config/cli-proxy-api .local/share/cli-proxy-api .local/share/tailnet-renew cli-proxy-login-all.sh .npmrc .yarnrc .gitconfig .docker .pki; do
  [ -e "${HOME}/${p}" ] && EXISTING_01+=("${p}")
done
[ "${#EXISTING_01[@]}" -gt 0 ] && tar_and_upload "01-credentials-and-auth.tar.zst" -C "${HOME}" "${EXISTING_01[@]}"

EXISTING_02=()
for p in .agents .claude .claude.json .codex .gemini .cursor .opencode .config/t3-pstack .config/t3code .config/t3code-v2 .config/Antigravity .config/opencode .config/systemd .config/Cursor .config/Code .local/bin .local/share/opencode .local/share/claude .local/share/cursor-agent .local/share/agent-guard .local/share/gh .local/share/devserve bin agentic-box-setup .zshrc .zshenv .zprofile .profile .p10k.zsh .zsh_history .bash_history .zsh; do
  [ -e "${HOME}/${p}" ] && EXISTING_02+=("${p}")
done
[ "${#EXISTING_02[@]}" -gt 0 ] && tar_and_upload "02-agent-configs-and-skills.tar.zst" "${COMMON_EXCLUDES[@]}" -C "${HOME}" "${EXISTING_02[@]}"

if [ -d "${HOME}/.t3" ]; then
  SQLITE_SNAP_DIR="${STAGE_DIR}/t3-sqlite-snap"
  rm -rf "${SQLITE_SNAP_DIR}"
  mkdir -p "${SQLITE_SNAP_DIR}/t3-sqlite-consistent"
  if [ -f "${HOME}/.t3/userdata/statev2.sqlite" ]; then
    rm -f "${SQLITE_SNAP_DIR}/t3-sqlite-consistent/statev2.sqlite"
    sqlite3 "${HOME}/.t3/userdata/statev2.sqlite" \
      "PRAGMA busy_timeout=10000; VACUUM INTO '${SQLITE_SNAP_DIR}/t3-sqlite-consistent/statev2.sqlite';"
    sqlite3 "${SQLITE_SNAP_DIR}/t3-sqlite-consistent/statev2.sqlite" "PRAGMA quick_check;" | tee -a "${LOG_FILE}"
  fi
  tar_and_upload "03-t3-userdata.tar.zst" \
    --exclude='.t3/caches' \
    --exclude='.t3/userdata/statev2.sqlite' \
    --exclude='.t3/userdata/statev2.sqlite-wal' \
    --exclude='.t3/userdata/statev2.sqlite-shm' \
    -C "${HOME}" .t3 \
    -C "${SQLITE_SNAP_DIR}" t3-sqlite-consistent/statev2.sqlite
  rm -rf "${SQLITE_SNAP_DIR}"
fi

# Restart T3 Code as soon as 01-03 are captured
cleanup

if [ "${MODE}" != "delta" ]; then
  DEV_ARGS=()
  for p in Development src t3code tailnet-devbox wt-archive; do
    [ -e "${HOME}/${p}" ] && DEV_ARGS+=(-C "${HOME}" "${p}")
  done
  # Optional extra root-level directories (space-separated, e.g. EXTRA_ROOT_DIRS="/opt/myproj")
  for extra in ${EXTRA_ROOT_DIRS:-}; do
    if [ -e "${extra}" ]; then
      DEV_ARGS+=(-C "$(dirname "${extra}")" "$(basename "${extra}")")
    fi
  done
  [ "${#DEV_ARGS[@]}" -gt 0 ] && tar_and_upload "04-development-and-projects.tar.zst" "${COMMON_EXCLUDES[@]}" "${DEV_ARGS[@]}"

  if [ -d "/srv/${CURRENT_USER}" ]; then
    SRV_ARGS=()
    for p in "/srv/${CURRENT_USER}"/*; do
      base="$(basename "${p}")"
      case "${base}" in
        t3-worktrees|pnpm-store|nx|store.out|move.log) continue ;;
        *) [ -e "${p}" ] && SRV_ARGS+=("${base}") ;;
      esac
    done
    [ "${#SRV_ARGS[@]}" -gt 0 ] && tar_and_upload "05-srv-projects.tar.zst" "${COMMON_EXCLUDES[@]}" -C "/srv/${CURRENT_USER}" "${SRV_ARGS[@]}"
    [ -d "/srv/${CURRENT_USER}/t3-worktrees" ] && tar_and_upload "06-t3-worktrees.tar.zst" "${COMMON_EXCLUDES[@]}" -C "/srv/${CURRENT_USER}" t3-worktrees
  fi

  if [ "${MODE}" = "full" ]; then
    PERS_ARGS=()
    for p in Desktop Documents Downloads Pictures Videos videos Music Postman temp .config/BraveSoftware .config/microsoft-edge; do
      [ -e "${HOME}/${p}" ] && PERS_ARGS+=("${p}")
    done
    [ "${#PERS_ARGS[@]}" -gt 0 ] && tar_and_upload "07-home-personal-and-misc.tar.zst" "${COMMON_EXCLUDES[@]}" -C "${HOME}" "${PERS_ARGS[@]}"
  fi
fi

rclone copyto "${MANIFEST_FILE}" "${REMOTE_DIR}/MANIFEST.txt"
rclone copyto "${SUMS_FILE}" "${REMOTE_DIR}/SHA256SUMS"
log "=== BACKUP COMPLETE (${MODE}) ==="
rclone lsl "${REMOTE_DIR}" | tee -a "${LOG_FILE}"
