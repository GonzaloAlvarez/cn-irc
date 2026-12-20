#!/usr/bin/env bash
# cn-irc/test/run.sh — smoke test on a Linux Docker host (kaiser). Throwaway
# project `cn-irc-smoke` on an internal network: nothing is published, nothing
# reaches the internet, and it is removed afterwards (containers, network and
# its own volumes) unless --keep is given.
#
#   test/run.sh            run, print PASS/FAIL, clean up
#   test/run.sh --keep     leave the project running for inspection
#                          (remove with: docker compose -p cn-irc-smoke down -v)
#
# Proves: the kill-switch script installs on this kernel; the upstream image
# runs as 1024:100; a DCC SEND is received end to end and lands under
# <dir>/<username>/ owned 1024:100 with a verified CRC; scripts/bootstrap.py,
# snapshot.sh and probe.sh work; `npm run recovery-link` (break-glass) works;
# recreating the app (what every update does) leaves the IRC socket open.
#
# Linux only: step 1 needs /lib/modules, and file ownership on Docker Desktop
# bind mounts and volumes is not representative.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

P=cn-irc-smoke
export COMPOSE_FILE="$PWD/docker-compose.yml"
KEEP=0
case "${1:-}" in
  --keep) KEEP=1 ;;
  -h|--help) sed -n '/^#!/d; /^[^#]/q; s/^# \{0,1\}//p' "$0"; exit 0 ;;
  "") ;;
  *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
esac

fail=0
section() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
pass() { printf '  \033[1;32mPASS\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31mFAIL\033[0m %s\n' "$*"; fail=1; }
judge() { if [[ "$1" -eq 0 ]]; then pass "$2"; else bad "$3"; fi; }  # judge <exit status> <pass text> <fail text>
dc() { docker compose -p "$P" "$@"; }
indent() { sed 's/^/      /' "$@"; }

TFDIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TFDIR"
  if (( KEEP )); then echo "left running: docker compose -p $P down -v   # to remove"; else dc down -v --remove-orphans >/dev/null 2>&1; fi
}
trap cleanup EXIT
dc down -v --remove-orphans >/dev/null 2>&1

section "1. kill-switch script on this kernel (scratch namespace, no network)"
out="$(docker run --rm --network none --cap-add NET_ADMIN --cap-add SYS_MODULE \
  -v /lib/modules:/lib/modules:ro -v "$PWD/../kill-switch:/kill-switch:ro" \
  -e APP_UID=1024 -e DECODER_UID=1000 --entrypoint sh tailscale/tailscale:latest -c \
  'sed "s#^exec /usr/local/bin/containerboot#echo RULES-INSTALLED#" /kill-switch/ts-irc-init.sh | sh; echo "--- v6"; ip6tables -S OUTPUT 2>&1' 2>&1)"
if grep -q RULES-INSTALLED <<<"$out"; then pass "all rules installed (owner match, DROP/REJECT, v4$(grep -q -- '--uid-owner' <<<"${out#*--- v6}" && echo ' + v6'))"; else bad "the script aborted:"; fi
est="$(grep -n -- 'ctstate RELATED,ESTABLISHED' <<<"${out%%--- v6*}" | head -1 | cut -d: -f1)"
drp="$(grep -n -- '-o lo -m owner --uid-owner 1000 -j DROP' <<<"${out%%--- v6*}" | head -1 | cut -d: -f1)"
ts0="$(grep -n -- '-A OUTPUT -o tailscale0 -j ACCEPT' <<<"${out%%--- v6*}" | head -1 | cut -d: -f1)"
if [[ -n "$est" && -n "$drp" && -n "$ts0" && "$est" -lt "$drp" && "$drp" -lt "$ts0" ]]; then
  pass "rule order: replies → decoder loopback DROP → exit node"
else
  bad "unexpected rule order (ESTABLISHED line ${est:-?}, decoder DROP ${drp:-?}, tailscale0 ${ts0:-?})"
fi
if (( fail )); then indent <<<"$out"; fi

section "2. stack up (as 1024:100)"
if dc up -d init-perms fakeirc netns lurker-engine lurker >/dev/null 2>&1; then pass "containers created"; else bad "docker compose up failed"; dc up -d init-perms fakeirc netns lurker-engine lurker 2>&1 | tail -5; fi
st=starting
for _ in $(seq 1 60); do
  st="$(docker inspect --format '{{.State.Health.Status}}' "${P}-lurker-1" 2>/dev/null || echo missing)"
  [[ "$st" == "healthy" ]] && break
  sleep 3
done
if [[ "$st" == "healthy" ]]; then pass "lurker healthy (healthcheck command works)"; else bad "lurker is '$st'"; fi
est="$(docker inspect --format '{{.State.Health.Status}}' "${P}-lurker-engine-1" 2>/dev/null || echo missing)"
if [[ "$est" == "healthy" ]]; then pass "lurker-engine healthy"; else bad "lurker-engine is '$est'"; fi
ident="$(dc exec -T lurker id 2>/dev/null)"
grep -q 'uid=1024 gid=100' <<<"$ident"; judge $? "runs as $ident" "unexpected identity: $ident"

section "3. DCC receive through the REST API"
if dc run --rm driver; then pass "driver: every assertion held"; else bad "driver failed"; fi

section "4. the file on disk"
listing="$(dc exec -T lurker sh -c 'stat -c "%u:%g %s %n" /downloads/smoke/* 2>&1')"
if grep -qE '^1024:100 [0-9]+ /downloads/smoke/cn-irc-smoke_\[[0-9A-F]{8}\]\.bin$' <<<"$listing"; then
  pass "$listing"
else
  bad "expected one file owned 1024:100 under /downloads/smoke/: $listing"
fi

section "5. scripts against the instance"
if CN_IRC_PROJECT="$P" CN_IRC_TEXTFILE_DIR="$TFDIR" ../scripts/snapshot.sh >"$TFDIR/snapshot.log" 2>&1; then
  snaps="$(dc exec -T lurker sh -c 'ls /app/data/snapshots /app/data/offsite' 2>&1 | tr '\n' ' ')"
  if grep -q 'lurker-.*\.db' <<<"$snaps" && grep -q 'lurker\.version' <<<"$snaps" && grep -q '^irc_snapshot_last_success_timestamp_seconds ' "$TFDIR/irc_snapshot.prom"; then
    pass "snapshot.sh: $(tail -1 "$TFDIR/snapshot.log" | sed 's/^.*\] //')"
  else
    bad "snapshot.sh ran but its outputs are missing: $snaps"
  fi
else
  bad "snapshot.sh failed:"; indent "$TFDIR/snapshot.log"
fi
if CN_IRC_PROJECT="$P" CN_IRC_TEXTFILE_DIR="$TFDIR" ../scripts/probe.sh >"$TFDIR/probe.log" 2>&1 \
   && grep -q '^irc_app_up 1$' "$TFDIR/irc_probe.prom" && grep -q '^irc_engine_up 1$' "$TFDIR/irc_probe.prom" \
   && grep -qE '^irc_engine_held_connections [1-9]' "$TFDIR/irc_probe.prom"; then
  pass "probe.sh: $(grep -E '^irc_(app_up|engine_up|engine_held_connections) ' "$TFDIR/irc_probe.prom" | tr '\n' ' ')"
else
  bad "probe.sh: unexpected metrics:"; indent "$TFDIR/probe.log" "$TFDIR/irc_probe.prom" 2>/dev/null
fi
link="$(dc exec -T lurker npm run --silent recovery-link -- smoke --url https://irc.example.test 2>&1 | tail -5)"
grep -q 'https://irc.example.test/' <<<"$link"; judge $? "recovery-link (break-glass) mints a link as UID 1024" "recovery-link: $link"

section "6. the engine keeps IRC connected across an app recreate"
# What every Watchtower update of the app does. The fake server logs each
# registration and each closed socket; neither count may move.
reg_before="$(dc logs fakeirc 2>&1 | grep -c 'registered smoker')"
drop_before="$(dc logs fakeirc 2>&1 | grep -c 'client smoker disconnected')"
dc up -d --force-recreate --no-deps lurker >/dev/null 2>&1
st=starting
for _ in $(seq 1 60); do
  st="$(docker inspect --format '{{.State.Health.Status}}' "${P}-lurker-1" 2>/dev/null || echo missing)"
  [[ "$st" == "healthy" ]] && break
  sleep 3
done
sleep 5
reg_after="$(dc logs fakeirc 2>&1 | grep -c 'registered smoker')"
drop_after="$(dc logs fakeirc 2>&1 | grep -c 'client smoker disconnected')"
if [[ "$st" == "healthy" && "$reg_before" -ge 1 && "$reg_after" == "$reg_before" && "$drop_after" == "$drop_before" ]]; then
  pass "app recreated; the IRC socket stayed open (registrations $reg_after, disconnects $drop_after — unchanged)"
else
  bad "app recreate disturbed IRC: lurker '$st', registrations $reg_before → $reg_after, disconnects $drop_before → $drop_after"
fi
if CN_IRC_PROJECT="$P" CN_IRC_TEXTFILE_DIR="$TFDIR" ../scripts/probe.sh >"$TFDIR/probe.log" 2>&1 \
   && grep -qE '^irc_engine_held_connections [1-9]' "$TFDIR/irc_probe.prom"; then
  pass "the new app attached to the engine's held connection ($(grep -E '^irc_engine_held_connections ' "$TFDIR/irc_probe.prom"))"
else
  bad "after the recreate the engine reports no held connection"; indent "$TFDIR/irc_probe.prom" 2>/dev/null
fi

if (( fail )); then
  section "logs"
  dc logs --tail=60 lurker lurker-engine fakeirc 2>&1 | sed 's/^/  /'
  printf '\n\033[1;31msmoke test: FAILED\033[0m\n'
  exit 1
fi
printf '\n\033[1;32msmoke test: all checks passed\033[0m\n'
