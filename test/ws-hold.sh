#!/usr/bin/env bash
# cn-irc/test/ws-hold.sh — hold Lurker's WebSocket open through BOTH ingresses
# at once and report whether each survived. Run on an operator machine that
# owns the Kauket store (the admin credentials are read from it, never
# printed), is on the LAN, and has the tailnet SOCKS proxy on 127.0.0.1:1055.
#
#   test/ws-hold.sh [seconds]      default 660 (11 minutes)
#
# Signs in over the LAN name to mint a session token, holds one socket through
# kaiser's traefik-lan (step-ca) and one through the VPS traefik-lab (Let's
# Encrypt, via the proxy), then signs the session out.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

SECONDS_TO_HOLD="${1:-660}"
CA="${CN_HOME_CA:-$HOME/dev/cn-home/certs/root_ca.crt}"
HOST=irc.lab.gn.al
[[ -f "$CA" ]] || { echo "step-ca root not found at $CA (set CN_HOME_CA)"; exit 1; }

creds="$(kauket get kaiser.cn_irc_env --stdout 2>/dev/null | grep -E '^LURKER_ADMIN_(USER|PASSWORD)=')"
[[ -n "$creds" ]] || { echo "could not read kaiser.cn_irc_env from Kauket"; exit 1; }
LURKER_ADMIN_USER="$(sed -n 's/^LURKER_ADMIN_USER=//p' <<<"$creds")"
LURKER_ADMIN_PASSWORD="$(sed -n 's/^LURKER_ADMIN_PASSWORD=//p' <<<"$creds")"
unset creds
export LURKER_ADMIN_USER LURKER_ADMIN_PASSWORD

api() {  # api <path> [token]  → body on stdout (POST, JSON credentials unless a token is given)
  CA="$CA" HOST="$HOST" API_PATH="$1" API_TOKEN="${2:-}" python3 - <<'PY'
import json, os, ssl, sys, urllib.request
ctx = ssl.create_default_context(cafile=os.environ["CA"])
req = urllib.request.Request("https://%s%s" % (os.environ["HOST"], os.environ["API_PATH"]), method="POST")
if os.environ["API_TOKEN"]:
    req.add_header("Authorization", "Bearer " + os.environ["API_TOKEN"])
    data = None
else:
    req.add_header("Content-Type", "application/json")
    data = json.dumps({"username": os.environ["LURKER_ADMIN_USER"], "password": os.environ["LURKER_ADMIN_PASSWORD"]}).encode()
try:
    with urllib.request.urlopen(req, data=data, timeout=20, context=ctx) as r:
        sys.stdout.write(r.read().decode())
except Exception as exc:
    sys.stderr.write("request failed: %s\n" % exc)
    sys.exit(1)
PY
}

LURKER_TOKEN="$(api /api/auth/login/token | python3 -c 'import json,sys; print(json.load(sys.stdin).get("token",""))')"
unset LURKER_ADMIN_PASSWORD
[[ -n "$LURKER_TOKEN" ]] || { echo "sign-in failed (password changed in the UI?)"; exit 1; }
export LURKER_TOKEN
trap 'api /api/auth/logout "$LURKER_TOKEN" >/dev/null 2>&1' EXIT

./ws-hold.py --seconds "$SECONDS_TO_HOLD" --cafile "$CA" --label "LAN (traefik-lan, step-ca)" & lan=$!
./ws-hold.py --seconds "$SECONDS_TO_HOLD" --socks 127.0.0.1:1055 --label "tailnet (traefik-lab, LE)" & tail=$!
rc=0
wait "$lan" || rc=1
wait "$tail" || rc=1
exit "$rc"
