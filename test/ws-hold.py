#!/usr/bin/env python3
"""Hold Lurker's WebSocket open through an ingress and report whether it survived.

The live connection of the web client is a WebSocket on /ws. Two things in
front of it can break it without breaking the page: the same-origin check on
the upgrade (403 when a proxy does not forward the browser's Host) and a proxy
timeout that cuts long-lived connections. This opens the socket the way a
browser does (with an Origin header), answers the server's 30 s pings and
holds it for a while.

Standard library only. The session token comes from the environment
(LURKER_TOKEN) so it never appears in a process list.

  LURKER_TOKEN=... test/ws-hold.py --seconds 660 --cafile ~/dev/cn-home/certs/root_ca.crt   # LAN (step-ca)
  LURKER_TOKEN=... test/ws-hold.py --seconds 660 --socks 127.0.0.1:1055                     # tailnet via the proxy

Exit status: 0 held for the whole time, 1 refused or dropped.
"""
import argparse
import base64
import os
import socket
import ssl
import struct
import sys
import time


def socks5(proxy, host, port):
    phost, pport = proxy.rsplit(":", 1)
    s = socket.create_connection((phost, int(pport)), timeout=20)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        raise OSError("SOCKS5 proxy refused the no-auth method")
    name = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
    head = s.recv(4)
    if len(head) < 4 or head[1] != 0:
        raise OSError("SOCKS5 connect failed")
    rest = {1: 4, 4: 16}.get(head[3])
    if rest is None:
        rest = s.recv(1)[0]
    s.recv(rest + 2)
    return s


def send_frame(sock, opcode, payload=b""):
    mask = os.urandom(4)
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", n)
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="irc.lab.gn.al")
    ap.add_argument("--seconds", type=int, default=660)
    ap.add_argument("--cafile")
    ap.add_argument("--socks")
    ap.add_argument("--label", default="")
    a = ap.parse_args()
    token = os.environ.get("LURKER_TOKEN", "")
    label = a.label or ("tailnet via " + a.socks if a.socks else "direct")
    if not token:
        print(f"[{label}] LURKER_TOKEN is empty")
        return 1

    raw = socks5(a.socks, a.host, 443) if a.socks else socket.create_connection((a.host, 443), timeout=20)
    ctx = ssl.create_default_context(cafile=a.cafile) if a.cafile else ssl.create_default_context()
    sock = ctx.wrap_socket(raw, server_hostname=a.host)
    issuer = dict(x[0] for x in sock.getpeercert().get("issuer", ()))
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((
        f"GET /ws?v=2 HTTP/1.1\r\nHost: {a.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nOrigin: https://{a.host}\r\n"
        f"Authorization: Bearer {token}\r\n\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    status = head.split(b"\r\n", 1)[0].decode("latin-1")
    if " 101 " not in status + " ":
        print(f"[{label}] upgrade refused: {status} (issuer {issuer.get('organizationName')})")
        return 1
    print(f"[{label}] upgraded: {status} (issuer {issuer.get('organizationName')}); holding {a.seconds}s", flush=True)

    start = time.time()
    frames = pings = 0
    sock.settimeout(5)
    leftover = head.split(b"\r\n\r\n", 1)[1]

    class Buf:
        data = leftover

    def recv_exact(n):
        while len(Buf.data) < n:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed by peer")
            Buf.data += chunk
        out, Buf.data = Buf.data[:n], Buf.data[n:]
        return out

    verdict = "held"
    try:
        while time.time() - start < a.seconds:
            try:
                b0, b1 = recv_exact(2)
            except socket.timeout:
                continue
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", recv_exact(8))[0]
            sock.settimeout(30)
            payload = recv_exact(n) if n else b""
            sock.settimeout(5)
            frames += 1
            if opcode == 0x9:
                pings += 1
                send_frame(sock, 0xA, payload)
            elif opcode == 0x8:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 0
                verdict = f"closed by the server (code {code})"
                break
    except (ConnectionError, OSError) as exc:
        verdict = f"dropped: {exc}"
    elapsed = int(time.time() - start)
    try:
        send_frame(sock, 0x8, struct.pack("!H", 1000))
        sock.close()
    except OSError:
        pass
    ok = verdict == "held"
    print(f"[{label}] {'PASS' if ok else 'FAIL'} {verdict} after {elapsed}s — {frames} frames, {pings} server pings answered")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
