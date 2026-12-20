#!/usr/bin/env python3
"""Will an IRC network accept the address this network namespace egresses from?

DEFAULT — passive, safe to run at any time. Finds the public address this
namespace leaves from and looks it up in the DNS blocklists IRC networks
consult. No IRC connection is made:

  docker run --rm -i --network container:cn-irc-ts-irc-1 python:3-alpine \
      python - < scripts/egress-preflight.py

  LISTED / not listed   rbl.ircbl.org       Undernet (rejects a listed address at
                                            registration: 465 "DNSBL listed")
                        dnsbl.dronebl.org   DroneBL, used by many networks
  UNKNOWN               the resolver cannot see the zone (its 127.0.0.2 test
                        record is missing) — an empty answer proves nothing

OPT-IN — register on a network to see what it says (SASL required, K-line…):

  … python - --register <your-nick> irc.libera.chat:6697:tls < scripts/egress-preflight.py

⚠ NEVER register with made-up identities. On 2026-12-20 the first version of
this script registered with random nick, username and real name and quit at
once. That is what a drone looks like: Undernet's automation matched the
identity against its patterns and put the EXIT ADDRESS on ircbl.org
("D regex pattern") — three Mullvad addresses in one evening, including the
one this stack used, which Undernet had accepted until then. A listing stays
until someone asks ircbl.org to remove it. So: the passive check is the
default, a registration needs a nick you would really use, and it is one
registration per network, not a sweep.

Arguments:
  --ip A.B.C.D           check this address instead of detecting the exit
  --socks HOST:PORT      detect the exit and register through a SOCKS5 proxy
                         (e.g. one of Mullvad's in-tunnel per-relay proxies)
  --register NICK        also register on the networks given as
                         host:port[:tls|:tls-insecure] (tls-insecure skips
                         certificate verification: IRCHighWay is self-signed)
  --user U --realname R  default to NICK

Standard library only. Exit status: 0 not listed anywhere and every requested
registration accepted, 1 otherwise.
"""
import json
import random
import socket
import ssl
import struct
import sys
import time

ZONES = [
    ("rbl.ircbl.org", "ircbl.org — Undernet and others"),
    ("dnsbl.dronebl.org", "DroneBL — used by many networks"),
]
DEADLINE_S = 60
REFUSAL_NUMERICS = {"465", "466", "464"}


# ── DNS (A + TXT) without third-party modules ────────────────────────────────
def resolver():
    try:
        with open("/etc/resolv.conf", encoding="utf-8") as fh:
            for line in fh:
                bits = line.split()
                if len(bits) >= 2 and bits[0] == "nameserver" and ":" not in bits[1]:
                    return bits[1]
    except OSError:
        pass
    return "1.1.1.1"


def dns_query(name, qtype, server):
    """Return (rcode, [records]) — A as dotted strings, TXT as joined text. rcode -1 = no answer."""
    qid = random.randint(0, 0xFFFF)
    packet = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        packet += bytes([len(label)]) + label.encode()
    packet += b"\x00" + struct.pack("!HH", qtype, 1)
    for _ in range(2):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(5)
        try:
            sock.sendto(packet, (server, 53))
            data, _ = sock.recvfrom(4096)
        except OSError:
            continue
        finally:
            sock.close()
        if len(data) < 12 or struct.unpack("!H", data[:2])[0] != qid:
            continue
        flags, qd, an = struct.unpack("!HHH", data[2:8])
        pos = 12

        def skip_name(p):
            while True:
                n = data[p]
                if n == 0:
                    return p + 1
                if n & 0xC0 == 0xC0:
                    return p + 2
                p += n + 1

        for _ in range(qd):
            pos = skip_name(pos) + 4
        out = []
        for _ in range(an):
            pos = skip_name(pos)
            rtype, _cls, _ttl, rdlen = struct.unpack("!HHIH", data[pos:pos + 10])
            pos += 10
            rdata = data[pos:pos + rdlen]
            pos += rdlen
            if rtype == 1 and qtype == 1 and rdlen == 4:
                out.append(socket.inet_ntoa(rdata))
            elif rtype == 16 and qtype == 16:
                text, p = "", 0
                while p < len(rdata):
                    n = rdata[p]
                    text += rdata[p + 1:p + 1 + n].decode("utf-8", "replace")
                    p += n + 1
                out.append(text)
        return flags & 0x000F, out
    return -1, []


def blocklists(ip):
    """Print one line per zone; return True when the address is on any of them."""
    rev = ".".join(reversed(ip.split(".")))
    server = resolver()
    listed = False
    for zone, what in ZONES:
        # Every DNSBL publishes a test record for 127.0.0.2. If this resolver
        # cannot see it, an empty answer for the real address means nothing
        # (some resolvers filter or fail these zones) — never call that clean.
        _, test = dns_query(f"2.0.0.127.{zone}", 1, server)
        if not test:
            print(f"UNKNOWN        {zone:18} resolver {server} does not answer for this zone (test record missing)  [{what}]")
            listed = True
            continue
        rcode, addrs = dns_query(f"{rev}.{zone}", 1, server)
        if rcode not in (0, 3):
            print(f"UNKNOWN        {zone:18} resolver {server} answered rcode {rcode}  [{what}]")
            listed = True
            continue
        if addrs:
            _, txt = dns_query(f"{rev}.{zone}", 16, server)
            print(f"LISTED         {zone:18} {', '.join(addrs)} {' / '.join(txt)}  [{what}]")
            listed = True
        else:
            print(f"not listed     {zone:18} [{what}]")
    return listed


# ── transport ────────────────────────────────────────────────────────────────
def socks5_connect(proxy, host, port):
    """Open host:port through a SOCKS5 proxy (no auth); the proxy resolves the name."""
    phost, pport = proxy.rsplit(":", 1)
    sock = socket.create_connection((phost, int(pport)), timeout=20)
    sock.sendall(b"\x05\x01\x00")
    if sock.recv(2) != b"\x05\x00":
        raise OSError("SOCKS5 proxy refused the no-auth method")
    name = host.encode()
    sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
    head = sock.recv(4)
    if len(head) < 4 or head[1] != 0:
        raise OSError(f"SOCKS5 connect failed (reply {head[1] if len(head) > 1 else '?'})")
    rest = {1: 4, 4: 16}.get(head[3])
    if rest is None:
        rest = sock.recv(1)[0]
    sock.recv(rest + 2)
    return sock


def exit_address(proxy):
    """(ip, description) of the address the world sees, asked from Mullvad's check service."""
    host = "am.i.mullvad.net"
    try:
        raw = socks5_connect(proxy, host, 443) if proxy else socket.create_connection((host, 443), timeout=20)
        sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        sock.sendall(f"GET /json HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nUser-Agent: cn-irc-egress-preflight\r\n\r\n".encode())
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        sock.close()
        body = data.split(b"\r\n\r\n", 1)[1]
        info = json.loads(body[body.index(b"{"):body.rindex(b"}") + 1])
    except (OSError, ValueError, IndexError) as exc:
        return None, f"could not determine the exit address: {exc}"
    where = info.get("mullvad_exit_ip_hostname") or info.get("organization") or "?"
    return info.get("ip"), f"{'Mullvad ' if info.get('mullvad_exit_ip') else 'NOT a Mullvad exit: '}{where}"


# ── opt-in registration ──────────────────────────────────────────────────────
def register(host, port, tls, proxy, nick, user, realname):
    """Return (verdict, detail, peer)."""
    ctx = None
    if tls:
        ctx = ssl.create_default_context()
        if tls == "insecure":
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
    if proxy:
        peers = [None]
    else:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            return "UNKNOWN", f"DNS failed: {exc}", "-"
        peers = list(dict.fromkeys(i[4][0] for i in infos))[:4]

    # A network name is a pool of servers. One that is down, or whose TLS is
    # broken, says nothing about how the network treats this address: try the
    # next one, and report UNKNOWN (never REFUSED) when none could be reached.
    sock = None
    peer = f"socks5://{proxy}" if proxy else peers[0]
    problems = []
    for candidate in peers:
        try:
            raw = socks5_connect(proxy, host, port) if proxy else socket.create_connection((candidate, port), timeout=12)
        except OSError as exc:
            problems.append(f"{candidate or proxy}: connect failed ({exc})")
            continue
        if ctx is None:
            sock = raw
        else:
            try:
                sock = ctx.wrap_socket(raw, server_hostname=host)
            except (ssl.SSLError, OSError) as exc:
                raw.close()
                problems.append(f"{candidate or proxy}: TLS failed ({exc})")
                continue
        if candidate:
            peer = candidate
        break
    if sock is None:
        return "UNKNOWN", "no server reachable — " + "; ".join(problems), peer
    sock.settimeout(5)

    def send(line):
        sock.sendall((line + "\r\n").encode())

    send(f"NICK {nick}")
    send(f"USER {user} 0 * :{realname}")
    buf = b""
    seen = []
    sasl_hint = False
    end = time.time() + DEADLINE_S
    try:
        while time.time() < end:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                text = line.decode("utf-8", "replace")
                seen.append(text)
                parts = text.split(" ")
                if parts[0] == "PING":
                    # Undernet does not finish registration without the PONG.
                    send("PONG " + " ".join(parts[1:]))
                    continue
                low = text.lower()
                if "sasl" in low:
                    sasl_hint = True
                if parts[0] == "ERROR":
                    return ("SASL-REQUIRED" if sasl_hint or "sasl" in low else "REFUSED"), text, peer
                if len(parts) > 1 and parts[1] in REFUSAL_NUMERICS:
                    return "REFUSED", text, peer
                if len(parts) > 1 and parts[1] == "433":
                    return "UNKNOWN", f"nick {nick} is in use — pick another one for the probe", peer
                if len(parts) > 1 and parts[1] == "001":
                    # Leave like a person would, not in the same second.
                    time.sleep(8)
                    send("QUIT :bye")
                    return "ACCEPTED", text, peer
    except OSError as exc:
        return "UNKNOWN", f"socket error: {exc}; last: {seen[-1] if seen else '-'}", peer
    finally:
        try:
            sock.close()
        except OSError:
            pass
    tail = " | ".join(seen[-3:]) if seen else "no data"
    if sasl_hint:
        return "SASL-REQUIRED", tail, peer
    return "UNKNOWN", f"no 001 within {DEADLINE_S}s; last: {tail}", peer


def parse_target(arg):
    bits = arg.split(":")
    mode = bits[2].lower() if len(bits) > 2 else ""
    tls = "insecure" if mode == "tls-insecure" else mode in ("tls", "1", "true", "ssl")
    return bits[0], int(bits[1]), tls


def take(args, flag):
    if flag not in args:
        return None
    i = args.index(flag)
    value = args[i + 1]
    del args[i:i + 2]
    return value


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return 0
    proxy = take(args, "--socks")
    ip = take(args, "--ip")
    nick = take(args, "--register")
    user = take(args, "--user") or nick
    realname = take(args, "--realname") or nick
    if args and not nick:
        print("networks are only contacted with --register <your-nick>; see --help (and its warning)")
        return 2

    failed = False
    if ip:
        print(f"address: {ip} (given)")
    else:
        ip, where = exit_address(proxy)
        print(f"exit address: {ip or '?'} — {where}")
        if not ip:
            return 1
    failed = blocklists(ip) or failed

    for arg in args:
        host, port, tls = parse_target(arg)
        verdict, detail, peer = register(host, port, tls, proxy, nick, user, realname)
        failed = failed or verdict != "ACCEPTED"
        print(f"{verdict:14} {host}:{port}{' tls' if tls else ''} via {peer} as {nick}")
        print(f"               {detail[:300]}")
        sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
