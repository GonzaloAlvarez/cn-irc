#!/usr/bin/env bash
# cn-irc/scripts/leak-test.sh — PASS/FAIL proof of the egress model. Run on
# kaiser from the repo directory, after the stack is up:
#
#   scripts/leak-test.sh           read-only checks (safe at any time)
#   scripts/leak-test.sh --drill   also clears the exit node for ~30 s to prove
#                                  the kill-switch holds; IRC connections and
#                                  running transfers may drop and reconnect
#
# What it proves:
#   1. the kill-switch rules are installed (v4 and v6), policy DROP
#   2. listeners: 8015 on every interface, 8016 and 8030 on loopback only
#   3. lurker, lurker-engine and lurker-previews all leave through a Mullvad
#      exit (am.i.mullvad.net says so)
#   4. the decoder (UID 1000) reaches the internet and its own port, but not
#      Lurker, the engine, node-exporter, traefik-lab, Consul or kaiser
#   5. the app (UID 1024) reaches the engine and the decoder, but no tailnet peer
#   6. (--drill) with the exit node cleared NOTHING leaves, then it comes back
#
# The checks run INSIDE the containers (docker compose exec), so each one is
# subject to the rules for that container's UID.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

P="${CN_IRC_PROJECT:-cn-irc}"
SIDE="${P}-ts-irc-1"
EXIT_NODE=100.64.0.17
VPS="$(grep -E '^INFRA_VPS_TAILNET_IP=' .env 2>/dev/null | cut -d= -f2-)"; VPS="${VPS:-100.64.0.1}"
GW="$(docker network inspect "${P}_default" --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null)"; GW="${GW:-172.30.13.128}"
DRILL=0
case "${1:-}" in
  --drill) DRILL=1 ;;
  -h|--help) sed -n '/^#!/d; /^[^#]/q; s/^# \{0,1\}//p' "$0"; exit 0 ;;
  "") ;;
  *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
esac

fail=0
section() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
pass() { printf '  \033[1;32mPASS\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31mFAIL\033[0m %s\n' "$*"; fail=1; }
judge() { if [[ "$1" -eq 0 ]]; then pass "$2"; else bad "$3"; fi; }  # judge <exit status> <pass text> <fail text>

# tcp <service> <host> <port> → open | closed   (4 s; a DROP shows as closed)
tcp() {
  docker compose -p "$P" exec -T -e T_HOST="$2" -e T_PORT="$3" "$1" node - 2>/dev/null <<'JS'
const net = require("net");
const s = net.connect({ host: process.env.T_HOST, port: Number(process.env.T_PORT) });
s.setTimeout(4000);
s.on("connect", () => { console.log("open"); process.exit(0); });
s.on("timeout", () => { console.log("closed"); process.exit(0); });
s.on("error", () => { console.log("closed"); process.exit(0); });
JS
}
expect() {  # expect <service> <host> <port> <open|closed> <what it is>
  local got; got="$(tcp "$1" "$2" "$3" | tail -1)"
  if [[ "$got" == "$4" ]]; then pass "$1 → $2:$3 $4 ($5)"; else bad "$1 → $2:$3 is '${got:-no answer}', expected $4 ($5)"; fi
}
# egress <service> → "<public ip> <true|false>" or "none"
egress() {
  docker compose -p "$P" exec -T "$1" node - 2>/dev/null <<'JS'
fetch("https://am.i.mullvad.net/json", { signal: AbortSignal.timeout(10000) })
  .then((r) => r.json()).then((j) => console.log(j.ip, j.mullvad_exit_ip))
  .catch(() => console.log("none"));
JS
}
# http_status <service> <url> → status code or 0
http_status() {
  docker compose -p "$P" exec -T -e T_URL="$2" "$1" node - 2>/dev/null <<'JS'
fetch(process.env.T_URL, { signal: AbortSignal.timeout(8000) })
  .then((r) => console.log(r.status)).catch(() => console.log(0));
JS
}

section "1. kill-switch rules"
r4="$(docker exec "$SIDE" iptables -S OUTPUT 2>/dev/null)"
grep -q -- '-P OUTPUT DROP' <<<"$r4"; judge $? "iptables OUTPUT policy is DROP" "iptables OUTPUT policy is not DROP"
n="$(grep -c -- '--uid-owner' <<<"$r4")"
if [[ "$n" -ge 8 ]]; then pass "$n UID-scoped rules (v4)"; else bad "only $n UID-scoped rules (v4), expected at least 8"; fi
if [[ "$(docker exec "$SIDE" cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null)" == "0" ]]; then
  r6="$(docker exec "$SIDE" ip6tables -S OUTPUT 2>/dev/null)"
  grep -q -- '-P OUTPUT DROP' <<<"$r6"; judge $? "ip6tables OUTPUT policy is DROP" "ip6tables OUTPUT policy is not DROP"
  n6="$(grep -c -- '--uid-owner' <<<"$r6")"
  if [[ "$n6" -ge 4 ]]; then pass "$n6 UID-scoped rules (v6)"; else bad "only $n6 UID-scoped rules (v6), expected at least 4"; fi
else
  pass "IPv6 is disabled in the namespace"
fi
resolv="$(docker exec "$SIDE" cat /etc/resolv.conf 2>/dev/null)"
grep -q '^nameserver 100\.100\.100\.100' <<<"$resolv"; judge $? "resolver is MagicDNS (lookups ride the tailnet to the exit node)" "resolv.conf is not MagicDNS"

section "2. listeners in the namespace"
ls_out="$(docker exec "$SIDE" netstat -tln 2>/dev/null)"
grep -qE '(0\.0\.0\.0|:::)[:]?8015 ' <<<"$ls_out"; judge $? "8015 (Lurker) on every interface" "8015 is not bound on every interface"
for port in 8016 8030; do
  if grep -qE "127\.0\.0\.1:${port} " <<<"$ls_out" && ! grep -qE "(0\.0\.0\.0|:::)[:]?${port} " <<<"$ls_out"; then
    pass "$port on loopback only"
  else
    bad "$port is not loopback-only: $(grep -E "[:.]${port} " <<<"$ls_out" | tr -s ' ' | tr '\n' ';')"
  fi
done

section "3. egress identity"
for s in lurker lurker-engine lurker-previews; do
  got="$(egress "$s" | tail -1)"
  if [[ "$got" == *" true" ]]; then pass "$s leaves through Mullvad (${got% *})"; else bad "$s egress: ${got:-no answer} (expected a Mullvad exit)"; fi
done

section "4. decoder isolation (lurker-previews, UID 1000)"
expect lurker-previews 127.0.0.1 8015 closed "Lurker"
expect lurker-previews 127.0.0.1 8016 closed "IRC engine"
expect lurker-previews 127.0.0.1 9100 closed "node-exporter"
expect lurker-previews ::1 8015 closed "Lurker over IPv6 loopback"
expect lurker-previews "$VPS" 443 closed "traefik-lab on the VPS"
expect lurker-previews "$VPS" 8500 closed "Consul on the VPS"
expect lurker-previews "$GW" 22 closed "kaiser's sshd through the bridge gateway"
expect lurker-previews 127.0.0.1 8030 open "its own port (healthcheck)"
expect lurker-previews 1.1.1.1 443 open "the internet"
st="$(http_status lurker http://127.0.0.1:8030/health | tail -1)"
if [[ "$st" == "200" ]]; then pass "decoder self-test passes (/health 200, asked from lurker)"; else bad "decoder /health answered ${st:-nothing} (503 = its self-test found a reachable private target)"; fi

section "5. app containment (lurker, UID 1024)"
expect lurker 127.0.0.1 8016 open "IRC engine"
expect lurker 127.0.0.1 8030 open "decoder"
expect lurker 1.1.1.1 443 open "the internet"
expect lurker "$VPS" 8500 closed "Consul on the VPS"
expect lurker "$VPS" 443 closed "traefik-lab on the VPS"
expect lurker "$GW" 22 closed "kaiser's sshd through the bridge gateway"
expect lurker-engine 1.1.1.1 443 open "the internet"
expect lurker-engine "$VPS" 8500 closed "Consul on the VPS"

if (( DRILL )); then
  section "6. kill-switch drill (exit node cleared for ~30 s)"
  restore() { docker exec "$SIDE" tailscale set --exit-node="$EXIT_NODE" --exit-node-allow-lan-access=true >/dev/null 2>&1; }
  trap restore EXIT
  if docker exec "$SIDE" tailscale set --exit-node= >/dev/null 2>&1; then
    sleep 5
    for s in lurker lurker-engine lurker-previews; do
      got="$(egress "$s" | tail -1)"
      if [[ "$got" == "none" ]]; then pass "$s: nothing leaves without the exit node"; else bad "$s LEAKS without the exit node: $got"; fi
    done
    expect lurker 1.1.1.1 443 closed "the internet, no exit node"
  else
    bad "could not clear the exit node"
  fi
  restore; trap - EXIT
  got=none
  for _ in $(seq 1 12); do
    got="$(egress lurker | tail -1)"; [[ "$got" == *" true" ]] && break; sleep 5
  done
  if [[ "$got" == *" true" ]]; then pass "exit node restored, egress is Mullvad again (${got% *})"; else bad "egress did not come back: $got — run: docker exec $SIDE tailscale set --exit-node=$EXIT_NODE --exit-node-allow-lan-access=true"; fi
fi

echo
if (( fail )); then printf '\033[1;31mleak-test: FAILED\033[0m\n'; exit 1; fi
printf '\033[1;32mleak-test: all checks passed\033[0m\n'
