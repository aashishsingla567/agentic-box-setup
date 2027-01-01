# shellcheck shell=bash
# Shared helpers. Each installer has a private temporary directory.
have() { command -v "$1" >/dev/null 2>&1; }
need_node() {
  have node || { echo "Install base.node first." >&2; return 1; }
  node -e 'const [a,b]=process.versions.node.split(".").map(Number); if (!((a===22&&b>=16)||(a===24&&b>=10)||a>24)) process.exit(1)' || {
    echo "Node 22.16+, 24.10+ or newer is required." >&2; return 1;
  }
}
fetch_to_file() { curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 "$1" -o "$2"; }
# Verify a downloaded file against a 64-hex SHA-256 digest when provided.
# Dynamic vendor bootstrap URLs do not publish fixed checksums, so callers may
# pass EXPECTED_SHA256 (or a fetched release digest) when pinning a build.
verify_sha256() {
  local file="$1" expected="${2:-}"
  [ -n "$expected" ] || return 0
  if ! printf '%s' "$expected" | grep -qE '^[0-9a-fA-F]{64}$'; then
    echo "Invalid SHA-256 digest format for ${file}." >&2
    return 1
  fi
  printf '%s  %s\n' "${expected,,}" "$file" | sha256sum --check --quiet
}
AGENTIC_TMP=$(mktemp -d -t agentic-tool.XXXXXXXX)
trap 'rm -rf -- "$AGENTIC_TMP"' EXIT
