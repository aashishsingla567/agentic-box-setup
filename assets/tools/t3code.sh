#!/bin/bash
# T3 Code: `t3` terminal CLI + desktop app (.deb, latest GitHub release).
set -euo pipefail
. "$(dirname "$0")/common.sh"

echo "--- t3 CLI ---"
fetch_to_file https://t3.codes/install.sh "${AGENTIC_TMP}/t3-install.sh"
sh "${AGENTIC_TMP}/t3-install.sh"
rm -f "${AGENTIC_TMP}/t3-install.sh"
t3 --version

[[ ${AGENTIC_DESKTOP:-false} == true ]] || exit 0

echo "--- T3 Code desktop ---"
ASSET_META=$(curl -fsSL https://api.github.com/repos/pingdotgg/t3code/releases/latest \
  | python3 -c "import sys,json; r=json.load(sys.stdin); v=r['tag_name']; name=f'T3-Code-{v.lstrip(\"v\")}-amd64.deb'; a={x['name']:x for x in r.get('assets',[])}.get(name,{}); d=a.get('digest') or ''; print(v); print(d[7:] if d.startswith('sha256:') else '')")
VER=$(printf '%s\n' "$ASSET_META" | sed -n '1p')
DEB_SHA=$(printf '%s\n' "$ASSET_META" | sed -n '2p')
fetch_to_file \
  "https://github.com/pingdotgg/t3code/releases/download/${VER}/T3-Code-${VER#v}-amd64.deb" \
  "${AGENTIC_TMP}/t3code.deb"
verify_sha256 "${AGENTIC_TMP}/t3code.deb" "${EXPECTED_SHA256:-$DEB_SHA}"
sudo apt-get install -y "${AGENTIC_TMP}/t3code.deb"
rm -f "${AGENTIC_TMP}/t3code.deb"
dpkg-query -W -f='t3code ${Version}\n' t3code
