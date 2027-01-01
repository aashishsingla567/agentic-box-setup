#!/usr/bin/env bash
# Restore a devbox migration backup from Google Drive onto a fresh t3os machine
# and install all required runtimes so development resumes seamlessly.
#
# Usage:
#   ./migration/t3os-restore.sh --remote gdrive:devbox-migration-YYYY-MM-DD [options]
set -euo pipefail

REMOTE_DIR=""
MODE="all"
DRY_RUN=0
SKIP_RUNTIMES=0
ENROLL_TAILSCALE=0
TAILSCALE_LOGIN_SERVER=""
STAGE_DIR="${HOME}/.cache/devbox-restore-staging"
SOURCE_USER=""
EXTRA_ROOT_NAMES=""

usage() {
  cat <<'EOF'
Usage: t3os-restore.sh --remote <rclone-remote:folder> [options]

Options:
  --remote <remote:path>          Required. Example: gdrive:devbox-migration-2026-12-26
  --core-only                     Restore only core agentic stack (01, 02, 03, 08) for fast bring-up
  --all                           Restore all archives including projects & worktrees (default)
  --verify-only                   Run post-restore health checks without downloading or extracting
  --skip-runtimes                 Skip installing Node/pnpm/bun/uv/gh runtimes
  --enroll-tailscale              Run 'sudo tailscale up' using the control server from MANIFEST.txt
  --tailscale-login-server <url>  Explicit Tailscale control server URL (overrides MANIFEST.txt)
  --extra-root-names "<names>"    Space-separated archive top-level names to restore to /<name>
  --source-user <name>            Original Linux username if different from current $USER
  --stage-dir <path>              Temporary staging directory (default: ~/.cache/devbox-restore-staging)
  --dry-run                       Download MANIFEST.txt & SHA256SUMS and print planned actions only
  -h, --help                      Show this help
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
    --verify-only)
      MODE="verify"
      shift
      ;;
    --skip-runtimes)
      SKIP_RUNTIMES=1
      shift
      ;;
    --enroll-tailscale)
      ENROLL_TAILSCALE=1
      shift
      ;;
    --tailscale-login-server)
      TAILSCALE_LOGIN_SERVER="${2:-}"
      shift 2
      ;;
    --extra-root-names)
      EXTRA_ROOT_NAMES="${2:-}"
      shift 2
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

CURRENT_USER="$(id -un)"
CURRENT_GROUP="$(id -gn)"
mkdir -p "${HOME}/.local/bin" "${STAGE_DIR}"
export PATH="${HOME}/.local/bin:${HOME}/.bun/bin:${PATH}"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

run_verify() {
  echo "=== POST-RESTORE VERIFICATION ==="
  printf 'User:           %s (home=%s)\n' "${CURRENT_USER}" "${HOME}"
  printf 'Node:           %s\n' "$(node -v 2>/dev/null || echo MISSING)"
  printf 'pnpm:           %s\n' "$(pnpm -v 2>/dev/null || echo MISSING)"
  printf 'bun:            %s\n' "$(bun -v 2>/dev/null || echo MISSING)"
  printf 'gh:             %s\n' "$(gh --version 2>/dev/null | head -1 || echo MISSING)"
  printf 'cli-proxy-api:  %s\n' "$(systemctl --user is-active cli-proxy-api.service 2>/dev/null || echo inactive)"
  printf 't3code:         %s\n' "$(systemctl --user is-active t3code.service 2>/dev/null || echo inactive)"
  printf 'Port 8317:      %s\n' "$(ss -tln 2>/dev/null | grep -q ':8317 ' && echo LISTENING || echo NOT_LISTENING)"
  printf 'Port 3773:      %s\n' "$(ss -tln 2>/dev/null | grep -q ':3773 ' && echo LISTENING || echo NOT_LISTENING)"
  if [ -f "${HOME}/.t3/userdata/statev2.sqlite" ]; then
    printf 'T3 SQLite:      %s\n' "$(sqlite3 "${HOME}/.t3/userdata/statev2.sqlite" 'PRAGMA quick_check;' 2>/dev/null || echo ERROR)"
  fi
  if [ -L "${HOME}/.t3/worktrees" ]; then
    printf 'Worktrees link: %s -> %s\n' "${HOME}/.t3/worktrees" "$(readlink "${HOME}/.t3/worktrees")"
  fi
  if command -v tailscale >/dev/null 2>&1; then
    printf 'Tailscale:      %s\n' "$(tailscale status --json 2>/dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("BackendState"), d.get("Self",{}).get("DNSName",""))' 2>/dev/null || echo unknown)"
  fi
}

if [ "${MODE}" = "verify" ]; then
  run_verify
  exit 0
fi

if [ -z "${REMOTE_DIR}" ]; then
  echo "Error: --remote is required (e.g. --remote gdrive:devbox-migration-2026-12-26)" >&2
  usage >&2
  exit 1
fi

REMOTE_NAME="${REMOTE_DIR%%:*}"

ensure_base_tools() {
  local missing=()
  for pkg in zstd sqlite3 unzip curl jq ripgrep fzf zsh xvfb; do
    case "${pkg}" in
      ripgrep) command -v rg >/dev/null 2>&1 || missing+=("${pkg}") ;;
      xvfb) command -v xvfb-run >/dev/null 2>&1 || missing+=("${pkg}") ;;
      *) command -v "${pkg}" >/dev/null 2>&1 || missing+=("${pkg}") ;;
    esac
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    log "Installing base packages: ${missing[*]}"
    sudo apt-get update -qq
    sudo apt-get install -y -qq "${missing[@]}"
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

install_dev_runtimes() {
  local node_ver="${1:-24}"
  local pnpm_ver="${2:-}"

  # 1. nvm + Node
  export NVM_DIR="${HOME}/.nvm"
  if [ ! -s "${NVM_DIR}/nvm.sh" ]; then
    log "Installing nvm..."
    curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | PROFILE=/dev/null bash
  fi
  if [ -s "${NVM_DIR}/nvm.sh" ]; then
    # shellcheck disable=SC1091
    . "${NVM_DIR}/nvm.sh"
    local target_node="${node_ver#v}"
    [ -z "${target_node}" ] || [ "${target_node}" = "none" ] && target_node="24"
    log "Installing Node ${target_node} via nvm..."
    nvm install "${target_node}"
    nvm alias default "${target_node}"
    nvm use default
    local node_bin
    node_bin="$(dirname "$(which node)")"
    ln -sfn "$(dirname "${node_bin}")" "${NVM_DIR}/current"
    sudo ln -sf "${node_bin}/node" /usr/local/bin/node
    sudo ln -sf "${node_bin}/npm" /usr/local/bin/npm
    sudo ln -sf "${node_bin}/npx" /usr/local/bin/npx
  fi

  # 2. pnpm
  if ! command -v pnpm >/dev/null 2>&1; then
    log "Installing pnpm..."
    if [ -n "${pnpm_ver}" ] && [ "${pnpm_ver}" != "none" ]; then
      npm install -g "pnpm@${pnpm_ver}"
    else
      npm install -g pnpm
    fi
  fi

  # 3. bun
  if ! command -v bun >/dev/null 2>&1; then
    log "Installing bun..."
    curl -fsSL https://bun.sh/install | bash || log "WARN: bun install failed"
  fi

  # 4. uv
  if ! command -v uv >/dev/null 2>&1; then
    log "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh || log "WARN: uv install failed"
  fi

  # 5. GitHub CLI (gh)
  if ! command -v gh >/dev/null 2>&1; then
    log "Installing GitHub CLI (gh)..."
    if ! (sudo apt-get update -qq && sudo apt-get install -y -qq gh); then
      log "WARN: gh apt install failed"
    fi
  fi
}

ensure_rclone_remote() {
  if ! rclone listremotes 2>/dev/null | grep -qx "${REMOTE_NAME}:"; then
    cat <<EOF

rclone remote '${REMOTE_NAME}:' is not configured yet.
To authorize Google Drive on this machine:
  1. On any machine with a browser, run:  rclone authorize "drive"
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
    rm -f "${dest}"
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

ensure_base_tools
ensure_rclone_remote

log "Fetching MANIFEST.txt and SHA256SUMS from ${REMOTE_DIR}..."
rclone copyto "${REMOTE_DIR}/MANIFEST.txt" "${STAGE_DIR}/MANIFEST.txt"
rclone copyto "${REMOTE_DIR}/SHA256SUMS" "${STAGE_DIR}/SHA256SUMS"

cat "${STAGE_DIR}/MANIFEST.txt"
echo ""

MANIFEST_USER="$(awk '/^User:/ {print $2}' "${STAGE_DIR}/MANIFEST.txt" || true)"
MANIFEST_NODE="$(awk '/^NodeVersion:/ {print $2}' "${STAGE_DIR}/MANIFEST.txt" || true)"
MANIFEST_PNPM="$(awk '/^PnpmVersion:/ {print $2}' "${STAGE_DIR}/MANIFEST.txt" || true)"
MANIFEST_TS_URL="$(awk '/^TailscaleControlURL:/ {print $2}' "${STAGE_DIR}/MANIFEST.txt" || true)"
MANIFEST_EXTRA_ROOTS="$(sed -n 's/^ExtraRootNames: *//p' "${STAGE_DIR}/MANIFEST.txt" | head -n1 || true)"

SOURCE_USER="${SOURCE_USER:-${MANIFEST_USER:-${CURRENT_USER}}}"
if [ -z "${EXTRA_ROOT_NAMES}" ] && [ -n "${MANIFEST_EXTRA_ROOTS}" ]; then
  EXTRA_ROOT_NAMES="${MANIFEST_EXTRA_ROOTS}"
fi
if [ -z "${TAILSCALE_LOGIN_SERVER}" ] && [ -n "${MANIFEST_TS_URL}" ] && [ "${MANIFEST_TS_URL}" != "default" ]; then
  TAILSCALE_LOGIN_SERVER="${MANIFEST_TS_URL}"
fi

if [ "${SOURCE_USER}" != "${CURRENT_USER}" ]; then
  log "WARN: Backup user is '${SOURCE_USER}' but current user is '${CURRENT_USER}'."
  log "      Using the same username ('${SOURCE_USER}') is recommended so Git worktree and T3 SQLite paths match 1:1."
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
  [ "${SKIP_RUNTIMES}" -eq 0 ] && log "Would install runtimes: Node ${MANIFEST_NODE:-24}, pnpm ${MANIFEST_PNPM:-latest}, bun, uv, gh"
  [ -n "${TAILSCALE_LOGIN_SERVER}" ] && log "Detected Tailscale login server: ${TAILSCALE_LOGIN_SERVER}"
  exit 0
fi

if [ "${SKIP_RUNTIMES}" -eq 0 ]; then
  install_dev_runtimes "${MANIFEST_NODE:-24}" "${MANIFEST_PNPM:-}"
fi

# Ensure /srv/<user> exists
sudo mkdir -p "/srv/${CURRENT_USER}"
sudo chown "${CURRENT_USER}:${CURRENT_GROUP}" "/srv/${CURRENT_USER}"

for name in "${ARCHIVES[@]}"; do
  dl_rc=0
  download_and_verify "${name}" || dl_rc=$?
  if [ "${dl_rc}" -eq 1 ]; then
    continue
  elif [ "${dl_rc}" -ne 0 ]; then
    log "ERROR: Aborting restore because ${name} failed verification (rc=${dl_rc})." >&2
    exit "${dl_rc}"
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
          if [ -d "${item}" ] && [ -d "${HOME}/${base}" ]; then
            cp -a "${item}/." "${HOME}/${base}/"
          else
            cp -a "${item}" "${HOME}/${base}"
          fi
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
[ -d "${HOME}/.config/cli-proxy-api/auths" ] && chmod 700 "${HOME}/.config/cli-proxy-api/auths" || true

# Clean up Mint-only eCryptfs home-guard drop-ins so user services start cleanly on t3os
if [ -d "${HOME}/.config/systemd/user" ]; then
  log "Removing legacy eCryptfs drop-ins (agentic-home.conf) from user systemd units..."
  find "${HOME}/.config/systemd/user" -name 'agentic-home.conf' -delete

  if [ "${SOURCE_USER}" != "${CURRENT_USER}" ]; then
    log "Rewriting /home/${SOURCE_USER} -> ${HOME} in user systemd units..."
    find "${HOME}/.config/systemd/user" -type f \( -name '*.service' -o -name '*.conf' -o -name '*.socket' \) \
      -exec sed -i "s|/home/${SOURCE_USER}|${HOME}|g" {} +
  fi
fi

# Enable lingering and start core services (CLIProxyAPI first, then T3 Code & helper timers)
log "Enabling systemd user lingering and starting core agent services..."
sudo loginctl enable-linger "${CURRENT_USER}" || true
systemctl --user daemon-reload || true

if [ -f "${HOME}/.config/systemd/user/cli-proxy-api.service" ]; then
  systemctl --user enable --now cli-proxy-api.service || true
  sleep 2
fi

if [ -f "${HOME}/.config/systemd/user/t3code.service" ]; then
  systemctl --user enable --now t3code.service || true
  sleep 3
fi

for unit in cpa-soonest-reset.timer cpa-codex-cooldown-check.timer agentic-health.timer t3-macbook.socket; do
  if [ -f "${HOME}/.config/systemd/user/${unit}" ]; then
    systemctl --user enable --now "${unit}" || true
  fi
done

# Optional Tailscale enrollment
if [ "${ENROLL_TAILSCALE}" -eq 1 ] && command -v tailscale >/dev/null 2>&1; then
  if [ -n "${TAILSCALE_LOGIN_SERVER}" ]; then
    log "Enrolling Tailscale with control server ${TAILSCALE_LOGIN_SERVER}..."
    sudo tailscale up --login-server="${TAILSCALE_LOGIN_SERVER}"
  else
    log "Enrolling Tailscale..."
    sudo tailscale up
  fi
fi

run_verify

if [ "${ENROLL_TAILSCALE}" -eq 0 ] && [ -n "${TAILSCALE_LOGIN_SERVER}" ]; then
  echo ""
  echo "Tailscale enrollment command for your custom control server:"
  echo "  sudo tailscale up --login-server=${TAILSCALE_LOGIN_SERVER}"
fi

echo ""
echo "=== RESTORE COMPLETE (${MODE} mode) ==="
