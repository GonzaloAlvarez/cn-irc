#!/bin/sh
# ts-irc init — OUTPUT default-deny BEFORE tailscaled starts (the contract of
# cn-bittorrent/kill-switch/ts-torrent-init.sh), plus UID-scoped containment
# for the processes that share this network namespace.
#
# Why default-deny first: until tailscaled is up and the exit node is selected,
# the container's default route is the docker bridge → kaiser → home WAN. With
# OUTPUT at DROP nothing in the namespace can send a packet that way, at
# startup or later if the exit node goes away.
#
# Who lives here (see docker-compose.yml):
#   APP_UID      lurker + lurker-engine   IRC and DCC out to the internet;
#                                         needs loopback (engine, decoder),
#                                         needs no tailnet peer
#   DECODER_UID  lurker-previews          fetches and decodes whatever URLs
#                                         strangers paste; may ANSWER Lurker,
#                                         may not dial anything private
#   everything else (tailscaled, consul-register, promtail, node-exporter)
#
# Rules, first match wins, policy DROP:
#   1 fwmark 0x80000/0xff0000  tailscaled's own control / DERP / WireGuard
#                              packets (TS bypass mark, set by tailscaled)
#   2 ESTABLISHED,RELATED      replies only: to traefik-lan through the
#                              published port (needs
#                              --exit-node-allow-lan-access), to tailnet
#                              callers, and loopback servers answering. MUST
#                              precede the UID drops, or the decoder could not
#                              answer Lurker.
#   3 decoder → its own port   its Docker healthcheck (127.0.0.1:DECODER_PORT)
#   4 decoder → loopback       DROP: Lurker 8015, the engine 8016, exporters
#   5 MagicDNS on tailscale0   for everyone; never on eth0
#   6 decoder → private nets   DROP on any interface: RFC1918, link-local and
#                              the tailnet range (upstream's egress list)
#   7 app → tailnet            REJECT: by ACL every node reaches tag:infra
#                              :443 (all lab apps) and Consul :8500; Lurker
#                              needs neither
#   8 -o tailscale0            everything else leaves through the exit node
#   9 -o lo                    intra-namespace
#
# DROP (not REJECT) for the decoder: its self-test treats only a COMPLETED
# connect as a hole, and upstream requires timeouts so the signal is
# unambiguous. REJECT for the app: it should fail fast, and nothing tests it.
#
# Fail closed: any rule that cannot be installed aborts here, tailscaled never
# starts, the sidecar never turns healthy and no dependent gets a network.
# Unlike ts-torrent-init.sh, IPv6 is not best effort: the UID rules must exist
# in both families or not at all.
set -eu

: "${APP_UID:?APP_UID is required}" "${DECODER_UID:?DECODER_UID is required}"
DECODER_PORT="${DECODER_PORT:-8030}"
TAILNET4=100.64.0.0/10
TAILNET6=fd7a:115c:a1e0::/48
MAGICDNS4=100.100.100.100
MAGICDNS6=fd7a:115c:a1e0::53

rules4() {
  iptables -P OUTPUT DROP
  iptables -F OUTPUT
  iptables -A OUTPUT -m mark --mark 0x80000/0xff0000 -j ACCEPT
  iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  iptables -A OUTPUT -o lo -p tcp -d 127.0.0.1 --dport "$DECODER_PORT" -m owner --uid-owner "$DECODER_UID" -j ACCEPT
  iptables -A OUTPUT -o lo -m owner --uid-owner "$DECODER_UID" -j DROP
  iptables -A OUTPUT -o tailscale0 -d "$MAGICDNS4" -p udp --dport 53 -j ACCEPT
  iptables -A OUTPUT -o tailscale0 -d "$MAGICDNS4" -p tcp --dport 53 -j ACCEPT
  for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 "$TAILNET4"; do
    iptables -A OUTPUT -d "$net" -m owner --uid-owner "$DECODER_UID" -j DROP
  done
  iptables -A OUTPUT -d "$TAILNET4" -m owner --uid-owner "$APP_UID" -j REJECT
  iptables -A OUTPUT -o tailscale0 -j ACCEPT
  iptables -A OUTPUT -o lo -j ACCEPT
}

rules6() {
  ip6tables -P OUTPUT DROP
  ip6tables -F OUTPUT
  ip6tables -A OUTPUT -m mark --mark 0x80000/0xff0000 -j ACCEPT
  ip6tables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  ip6tables -A OUTPUT -o lo -m owner --uid-owner "$DECODER_UID" -j DROP
  ip6tables -A OUTPUT -o tailscale0 -d "$MAGICDNS6" -p udp --dport 53 -j ACCEPT
  ip6tables -A OUTPUT -o tailscale0 -d "$MAGICDNS6" -p tcp --dport 53 -j ACCEPT
  # fc00::/7 (unique local, which contains the tailnet prefix) and link-local
  for net in fc00::/7 fe80::/10; do
    ip6tables -A OUTPUT -d "$net" -m owner --uid-owner "$DECODER_UID" -j DROP
  done
  ip6tables -A OUTPUT -d "$TAILNET6" -m owner --uid-owner "$APP_UID" -j REJECT
  ip6tables -A OUTPUT -o tailscale0 -j ACCEPT
  ip6tables -A OUTPUT -o lo -j ACCEPT
}

echo "[kill-switch] installing iptables (v4) OUTPUT default-deny + UID rules (app=$APP_UID decoder=$DECODER_UID)"
rules4

if [ "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo 1)" = 0 ]; then
  echo "[kill-switch] installing ip6tables OUTPUT default-deny + UID rules"
  rules6
  ip6tables -S OUTPUT | grep -q -- '-P OUTPUT DROP' || { echo "[kill-switch] ip6tables policy is not DROP"; exit 1; }
else
  echo "[kill-switch] IPv6 is disabled in this namespace; no v6 rules needed"
fi

# Belt and braces: the rules the design depends on must really be there.
iptables -S OUTPUT | grep -q -- '-P OUTPUT DROP' || { echo "[kill-switch] iptables policy is not DROP"; exit 1; }
[ "$(iptables -S OUTPUT | grep -c -- '--uid-owner')" -ge 8 ] || { echo "[kill-switch] UID rules missing"; exit 1; }

echo "[kill-switch] active rules (v4):"
iptables -S OUTPUT
echo "[kill-switch] handing off to tailscaled"

exec /usr/local/bin/containerboot
