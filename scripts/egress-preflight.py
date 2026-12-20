#!/usr/bin/env python3
"""Does an IRC network accept the address this network namespace egresses from?

Registers a throwaway nick, answers PING (Undernet does not finish registration
without it), and reports one verdict per network:

  ACCEPTED       numeric 001 arrived
  SASL-REQUIRED  the network only takes this address with a registered account
  REFUSED        ERROR / 465 / K-line / G-line before 001
  UNKNOWN        nothing conclusive before the deadline

Standard library only. Run it from INSIDE the namespace whose egress you want to
test, e.g. on kaiser:

  docker run --rm -i --network container:cn-irc-ts-irc-1 python:3-alpine \
      python - < scripts/egress-preflight.py

Arguments (optional): [--socks proxyhost:port] host:port[:tls|:tls-insecure] ...
Default = the three cn-irc networks. `tls-insecure` skips certificate
verification (diagnosis only). `--socks` sends the probe through a SOCKS5 proxy,
e.g. one of Mullvad's in-tunnel per-relay proxies, to learn whether a different
exit address would be accepted.
Exit status: 0 all accepted, 1 anything else.
"""
import random
import socket
import ssl
import string
import sys
import time

DEFAULTS = [
    ("Libera.Chat", "irc.libera.chat", 6697, True),
    ("Undernet", "irc.undernet.org", 6667, False),
    ("IRCHighWay", "irc.irchighway.net", 6697, True),
]
DEADLINE_S = 60
REFUSAL_NUMERICS = {"465", "466", "464"}


def rand_name(n=7):
    # Letters only: Undernet (ircu) answers "USER: Bad username" to names with
    # digits in the middle, which would read as a refusal of the address.
    return "".join(random.choice(string.ascii_lowercase) for _ in range(n + 1))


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


def probe(host, port, tls, proxy=None):
    """Return (verdict, detail, peer_ip)."""
    if proxy:
        peer = f"socks5://{proxy}"
        try:
            raw = socks5_connect(proxy, host, port)
        except OSError as exc:
            return "UNKNOWN", f"proxy failed: {exc}", peer
    else:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            return "UNKNOWN", f"DNS failed: {exc}", "-"
        peer = infos[0][4][0]
        try:
            raw = socket.create_connection((peer, port), timeout=20)
        except OSError as exc:
            return "REFUSED", f"TCP connect failed: {exc}", peer
    sock = raw
    if tls:
        ctx = ssl.create_default_context()
        if tls == "insecure":
            # Diagnostic only: learn the network's verdict on this address when
            # the server's certificate does not verify (self-signed, expired).
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            sock = ctx.wrap_socket(raw, server_hostname=host)
        except (ssl.SSLError, OSError) as exc:
            raw.close()
            return "UNKNOWN", f"TLS failed: {exc}", peer
    sock.settimeout(5)
    nick = rand_name()

    def send(line):
        sock.sendall((line + "\r\n").encode())

    send(f"NICK {nick}")
    send(f"USER {rand_name()} 0 * :{rand_name()}")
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
                    send("PONG " + " ".join(parts[1:]))
                    continue
                low = text.lower()
                if "sasl" in low:
                    sasl_hint = True
                if parts[0] == "ERROR":
                    verdict = "SASL-REQUIRED" if sasl_hint or "sasl" in low else "REFUSED"
                    return verdict, text, peer
                if len(parts) > 1 and parts[1] in REFUSAL_NUMERICS:
                    return "REFUSED", text, peer
                if len(parts) > 1 and parts[1] == "433":
                    nick = rand_name()
                    send(f"NICK {nick}")
                    continue
                if len(parts) > 1 and parts[1] == "001":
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


def parse(arg):
    bits = arg.split(":")
    host, port = bits[0], int(bits[1])
    mode = bits[2].lower() if len(bits) > 2 else ""
    tls = "insecure" if mode == "tls-insecure" else mode in ("tls", "1", "true", "ssl")
    return (host, host, port, tls)


def main():
    args = sys.argv[1:]
    proxy = None
    if "--socks" in args:
        i = args.index("--socks")
        proxy = args[i + 1]
        del args[i:i + 2]
    targets = [parse(a) for a in args] or DEFAULTS
    ok = True
    for name, host, port, tls in targets:
        verdict, detail, peer = probe(host, port, tls, proxy)
        ok = ok and verdict == "ACCEPTED"
        print(f"{verdict:14} {name:12} {host}:{port}{' tls' if tls else ''} via {peer}")
        print(f"               {detail[:300]}")
        sys.stdout.flush()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
