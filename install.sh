#!/usr/bin/env bash
# Unified devbox setup entrypoint. No arguments show a read-only plan.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || {
  echo "devbox needs Python 3.10 or newer" >&2
  exit 1
}
exec /usr/bin/python3 "$ROOT/bin/devbox" setup "$@"
