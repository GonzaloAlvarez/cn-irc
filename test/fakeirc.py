#!/usr/bin/env python3
"""A minimal IRC server and a DCC sender in one process — smoke test only.

It speaks just enough IRC for Lurker to register and join a channel, then a
fake user `bot` offers a file to the client over classic active DCC SEND and
serves it on a TCP port of this container. Standard library only.

This is NOT a conformance test of the IRC side. Its job is to drive Lurker's
real DCC receive path: offer → approval → dial out → write → CRC check.
"""
import os
import socket
import struct
import threading
import time

import payload

SERVER = "smoke.test"
IRC_PORT = 6667
DCC_PORT = 5000
DCC_IP = os.environ.get("DCC_IP", "172.31.250.10")
DATA = payload.content()
NAME = payload.filename(DATA)


def log(msg):
    print(f"[fakeirc] {msg}", flush=True)


def ip_to_int(ip):
    return struct.unpack("!I", socket.inet_aton(ip))[0]


def dcc_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", DCC_PORT))
    srv.listen(5)
    log(f"DCC sender listening on {DCC_IP}:{DCC_PORT} ({NAME}, {len(DATA)} bytes)")
    while True:
        conn, peer = srv.accept()
        threading.Thread(target=dcc_send, args=(conn, peer), daemon=True).start()


def dcc_send(conn, peer):
    log(f"DCC connection from {peer[0]} — sending")
    try:
        conn.sendall(DATA)
        # Classic DCC: the receiver acknowledges with 4-byte big-endian totals.
        conn.settimeout(20)
        acked = 0
        buf = b""
        while acked < (len(DATA) & 0xFFFFFFFF):
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 4:
                acked = struct.unpack("!I", buf[:4])[0]
                buf = buf[4:]
        log(f"DCC done, peer acknowledged {acked} bytes")
    except OSError as exc:
        log(f"DCC connection ended: {exc}")
    finally:
        conn.close()


class Client(threading.Thread):
    def __init__(self, conn, peer):
        super().__init__(daemon=True)
        self.conn, self.peer = conn, peer
        self.nick = self.user = None
        self.welcomed = False
        self.offered = False
        self.lock = threading.Lock()

    def send(self, line):
        with self.lock:
            try:
                self.conn.sendall((line + "\r\n").encode())
            except OSError:
                pass

    def num(self, code, text):
        self.send(f":{SERVER} {code} {self.nick or '*'} {text}")

    def offer(self, delay=2.0):
        if self.offered:
            return
        self.offered = True

        def go():
            time.sleep(delay)
            ctcp = f"\x01DCC SEND {NAME} {ip_to_int(DCC_IP)} {DCC_PORT} {len(DATA)}\x01"
            self.send(f":bot!bot@{SERVER} PRIVMSG {self.nick} :{ctcp}")
            log(f"offered {NAME} to {self.nick}")

        threading.Thread(target=go, daemon=True).start()

    def welcome(self):
        self.welcomed = True
        self.num("001", f":Welcome to the smoke network {self.nick}!{self.user}@{self.peer[0]}")
        self.num("002", f":Your host is {SERVER}, running fakeirc")
        self.num("003", ":This server was created for one test")
        self.num("004", f"{SERVER} fakeirc o ov")
        self.num("005", "CHANTYPES=# PREFIX=(ov)@+ NETWORK=smoke CASEMAPPING=rfc1459 NICKLEN=30 CHANNELLEN=50 :are supported by this server")
        self.num("422", ":MOTD File is missing")
        log(f"registered {self.nick}")
        # Offer even if the client never joins a channel.
        self.offer(delay=6.0)

    def handle(self, line):
        parts = line.split(" ")
        cmd = parts[0].upper()
        if cmd == "CAP":
            sub = parts[1].upper() if len(parts) > 1 else ""
            if sub == "LS":
                self.send(f":{SERVER} CAP * LS :")
            elif sub == "REQ":
                self.send(f":{SERVER} CAP * NAK :{line.split(':', 1)[-1]}")
        elif cmd == "NICK" and len(parts) > 1:
            self.nick = parts[1].lstrip(":")
        elif cmd == "USER" and len(parts) > 1:
            self.user = parts[1]
        elif cmd == "PING":
            self.send(f":{SERVER} PONG {SERVER} {' '.join(parts[1:]) or ':' + SERVER}")
        elif cmd == "JOIN" and len(parts) > 1:
            for chan in parts[1].lstrip(":").split(","):
                self.send(f":{self.nick}!{self.user}@{self.peer[0]} JOIN {chan}")
                self.num("353", f"= {chan} :{self.nick} @bot")
                self.num("366", f"{chan} :End of /NAMES list.")
            self.offered = False
            self.offer(delay=1.5)
        elif cmd == "MODE" and len(parts) > 1 and parts[1].startswith("#"):
            self.num("324", f"{parts[1]} +nt")
        elif cmd == "WHO" and len(parts) > 1:
            self.num("315", f"{parts[1]} :End of /WHO list.")
        elif cmd == "WHOIS" and len(parts) > 1:
            self.num("318", f"{parts[-1]} :End of /WHOIS list.")
        elif cmd == "PRIVMSG" and len(parts) > 2 and parts[1].lower() == "bot" and "xdcc send" in line.lower():
            self.offered = False
            self.offer(delay=0.5)
        elif cmd == "QUIT":
            raise ConnectionError("quit")
        if not self.welcomed and self.nick and self.user:
            self.welcome()

    def run(self):
        buf = b""
        try:
            while True:
                chunk = self.conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", "replace").rstrip("\r")
                    if line:
                        self.handle(line)
        except (OSError, ConnectionError):
            pass
        finally:
            log(f"client {self.nick} disconnected")
            self.conn.close()


def main():
    threading.Thread(target=dcc_server, daemon=True).start()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", IRC_PORT))
    srv.listen(5)
    log(f"IRC listening on :{IRC_PORT}")
    while True:
        conn, peer = srv.accept()
        Client(conn, peer).start()


if __name__ == "__main__":
    main()
