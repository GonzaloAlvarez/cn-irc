#!/usr/bin/env bash
# cn-irc — idempotent bring-up on kaiser.lan.
#
# Prerequisites (host): amun core + `amun docker`, the raidnas NFS mount at
# /home/gonzalo/docker/data/nfs with /irc owned 1024:100, and the
# Kauket-managed .env:
#   kauket get kaiser.cn_irc_env
#   ./setup.sh --staged     first install: everything except consul-register,
#                           so no tailnet route exists while the kill-switch is
#                           proven (scripts/leak-test.sh --drill) and the admin
#                           is created over loopback
#   ./setup.sh              the full stack (adds the tailnet registration)
# Checks .env and the NFS contract, prepares ./data as the app's UID, brings
# the stack up, waits for /api/health and runs scripts/bootstrap.py
# (idempotent). Re-run after `git pull` or a `kauket get`. It never generates
# secrets.
#
# It uses `docker compose up -d`, which recreates only services whose config
# changed. Recreating ts-irc or lurker-engine disconnects from IRC; a changed
# .env value does that only if one of those two reads it.
set -euo pipefail
cd "$(dirname "$0")"

STAGED=0
case "${1:-}" in
  -h|--help) sed -n '/^#!/d; /^[^#]/q; s/^# \{0,1\}//p' "$0"; exit 0 ;;
  --staged) STAGED=1 ;;
  "") ;;
  *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
esac

log()  { printf '\n\033[1;36m[setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*" >&2; exit 1; }
env_get() { grep -E "^${1}=" .env 2>/dev/null | head -1 | cut -d= -f2- || true; }

[[ -f .env ]] || die ".env not found. Run: kauket get kaiser.cn_irc_env"
# Empty values here would not fail loudly: Lurker would mint a session secret
# of its own, store IRC passwords in plaintext, or be refused by the engine.
for k in SESSION_SECRET LURKER_SECRET_KEY LURKER_ENGINE_SECRET; do
  [[ -n "$(env_get "$k")" ]] || die "$k is empty in .env (retained material lives in Kauket: kaiser.cn_irc_env)"
done
for k in IRC_AUTHKEY LURKER_ADMIN_USER LURKER_ADMIN_PASSWORD INFRA_VPS_TAILNET_IP SMTP_HOST BACKUP_AWS_ACCESS_KEY_ID; do
  [[ -n "$(env_get "$k")" ]] || warn "$k is empty in .env"
done
command -v python3 >/dev/null || die "python3 is required (key check, scripts/bootstrap.py)"
LURKER_SECRET_KEY="$(env_get LURKER_SECRET_KEY)" python3 - <<'PY' || die "LURKER_SECRET_KEY must decode to 32 bytes (openssl rand -base64 32) — Lurker refuses to boot otherwise"
import base64, os, re, sys
raw = os.environ["LURKER_SECRET_KEY"].strip()
if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
    sys.exit(0)
try:
    pad = "=" * (-len(raw) % 4)
    sys.exit(0 if len(base64.b64decode(raw.replace("-", "+").replace("_", "/") + pad)) == 32 else 1)
except Exception:
    sys.exit(1)
PY

# ── NFS contract ────────────────────────────────────────────────────────────
NFS=/home/gonzalo/docker/data/nfs
DCC="$NFS/irc"
[[ "$(stat -f -c %T "$NFS" 2>/dev/null)" == "nfs" ]] || die "$NFS is not an NFS mount (placeholder dir?) — fix the mount first"
[[ -d "$DCC" ]] || die "$DCC missing — create it once: sudo install -d -o 1024 -g 100 $DCC"
[[ "$(stat -c %u:%g "$DCC")" == "1024:100" ]] || die "$DCC is owned by $(stat -c %u:%g "$DCC"); Lurker writes as 1024:100 (the only identity the Synology ACL grants)"

# ── local state: owned by the app's UID before Docker can create it as root ─
# ./data/uploads and ./data/offsite are also bind sources of the offen
# container: if they did not exist Docker would create them root-owned and
# Lurker (1024) could never write its uploads there.
sudo install -d -m 0750 -o 1024 -g 100 data data/snapshots data/offsite data/uploads
mkdir -p textfile
chmod +x kill-switch/ts-irc-init.sh scripts/*.sh scripts/*.py 2>/dev/null || true

# ── bring the stack up ──────────────────────────────────────────────────────
if (( STAGED )); then
  log "docker compose up -d (staged: everything except consul-register)"
  docker compose up -d --remove-orphans \
    ts-irc lurker-engine lurker lurker-previews promtail node-exporter backup ts-irc-watchdog
else
  log "docker compose up -d --remove-orphans"
  docker compose up -d --remove-orphans
fi

log "waiting for Lurker (up to 5m; a boot after an update migrates SQLite)"
for i in $(seq 1 60); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8015/api/health || true)"
  if [[ "$code" == "200" ]]; then log "/api/health answers after ${i}x5s"; break; fi
  sleep 5
  [[ $i -eq 60 ]] && die "Lurker never answered on 127.0.0.1:8015 (last HTTP '$code') — docker compose logs ts-irc lurker"
done

log "bootstrap (admin while the instance is empty, DCC grant — idempotent)"
scripts/bootstrap.py

LAB_DOMAIN="$(env_get LAB_DOMAIN)"; LAB_DOMAIN="${LAB_DOMAIN:-lab.gn.al}"
LAN_DOMAIN="$(env_get LAN_DOMAIN)"; LAN_DOMAIN="${LAN_DOMAIN:-kaiser.lan}"
ADMIN="$(env_get LURKER_ADMIN_USER)"
if (( STAGED )); then
  cat <<EOT


===============================================================
cn-irc is up WITHOUT its tailnet registration (staged first install).

  Next           :  scripts/leak-test.sh --drill     # prove the kill-switch before any IRC network exists
                    ./setup.sh                       # then the full stack
===============================================================
EOT
  exit 0
fi
cat <<EOT


===============================================================
cn-irc is up.

  Lurker         :  https://irc.${LAB_DOMAIN}         (canonical; LAN via step-ca, tailnet via LE)
                    https://irc.${LAN_DOMAIN}         (301 → canonical)
  Login          :  '${ADMIN}' — Lurker's own login (password in Kauket, add a passkey in Settings)
  Egress         :  Mullvad exit node + kill-switch   scripts/leak-test.sh [--drill]
  DCC downloads  :  ${DCC}/<username>/  (raidnas NFS, 1024:100)
  Snapshots      :  ./data/snapshots (6-hourly, scripts/snapshot.sh) · offen Sun 06:30
  Metrics        :  :9100 node + irc_* textfile (VPS scrapes irc.ts.gn.al)

  Then           :  amun docker        # boot unit (NFS-gated, after cn-paperless), reconcile, snapshot + probe crons
===============================================================
EOT
