#!/usr/bin/env python3
"""Smoke-test driver: walks Lurker's REST API through a real DCC receive.

  bootstrap (scripts/bootstrap.py, the production script) → sign in →
  add the fake network → approve the bot's offer → wait for `completed` →
  check the kept file (size, CRC verdict, SHA-256 of the downloaded bytes).

Standard library only. Exit status 0 = every assertion held.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import payload

BASE = os.environ.get("LURKER_URL", "http://lurker:8015").rstrip("/")
USER = os.environ["LURKER_ADMIN_USER"]
PASSWORD = os.environ["LURKER_ADMIN_PASSWORD"]
IRC_HOST = os.environ.get("IRC_HOST", "172.31.250.10")
DATA = payload.content()
failed = False


def call(method, path, body=None, token=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out, status = resp.read(), resp.status
    except urllib.error.HTTPError as exc:
        out, status = exc.read(), exc.code
    except OSError as exc:
        return 0, (b"" if raw else {"error": str(exc)})
    if raw:
        return status, out
    try:
        return status, json.loads(out or b"{}")
    except ValueError:
        return status, {}


def check(ok, what, detail=""):
    global failed
    print(f"  {'PASS' if ok else 'FAIL'} {what}{(' — ' + str(detail)) if detail and not ok else ''}", flush=True)
    failed = failed or not ok
    return ok


def wait_for(what, fn, tries=90, pause=2):
    for _ in range(tries):
        got = fn()
        if got:
            return got
        time.sleep(pause)
    check(False, what, "timed out")
    return None


def main():
    print("[drive] waiting for Lurker", flush=True)
    if not wait_for("Lurker /api/health", lambda: call("GET", "/api/health")[0] == 200):
        return 1
    status, body = call("GET", "/api/auth/setup-status")
    check(status == 200 and body.get("needsSetup") is True, "fresh instance reports needsSetup", body)

    rc = subprocess.run([sys.executable, "/scripts/bootstrap.py"], env={**os.environ, "LURKER_URL": BASE}).returncode
    check(rc == 0, "scripts/bootstrap.py (admin + DCC grant)", f"exit {rc}")
    rc = subprocess.run([sys.executable, "/scripts/bootstrap.py"], env={**os.environ, "LURKER_URL": BASE}).returncode
    check(rc == 0, "scripts/bootstrap.py is idempotent (second run)", f"exit {rc}")

    status, body = call("POST", "/api/auth/login/token", {"username": USER, "password": PASSWORD})
    if not check(status == 200 and body.get("token"), "sign in with the bootstrap credentials", body):
        return 1
    token = body["token"]
    check(body.get("user", {}).get("role") == "admin", "the bootstrap account is an admin", body.get("user"))

    status, cfg = call("GET", "/api/dcc/config", token=token)
    check(status == 200 and cfg.get("receive") is True and cfg.get("chat") is True, "DCC chat + receive granted", cfg)
    check(cfg.get("send") is False, "DCC send stays off", cfg)

    status, body = call("POST", "/api/networks", {
        "name": "smoke", "host": IRC_HOST, "port": 6667, "tls": False,
        "nick": "smoker", "username": "smoker", "realname": "cn-irc smoke test",
        "autoconnect": True, "default_channel": "#smoke",
    }, token=token)
    if not check(status in (200, 201), "add the fake network", body):
        return 1

    def pending():
        _, out = call("GET", "/api/dcc/?limit=50", token=token)
        rows = [t for t in out.get("transfers", []) if t.get("direction") == "recv"]
        return next((t for t in rows if t.get("state") == "pending_approval"), None)

    offer = wait_for("the bot's DCC offer arrives (pending_approval)", pending)
    if not offer:
        _, out = call("GET", "/api/dcc/?limit=50", token=token)
        print("[drive] transfers:", json.dumps(out)[:1500], flush=True)
        return 1
    check(True, "the bot's DCC offer arrives (pending_approval)")
    tid = offer["id"]
    status, body = call("POST", f"/api/dcc/{tid}/accept", token=token)
    check(status == 200, "accept the offer", body)

    def finished():
        _, out = call("GET", "/api/dcc/?limit=50", token=token)
        row = next((t for t in out.get("transfers", []) if t.get("id") == tid), None)
        if row and row.get("state") in ("completed", "failed", "rejected", "cancelled"):
            return row
        return None

    row = wait_for("the transfer finishes", finished)
    if not row:
        return 1
    check(row.get("state") == "completed", "the transfer completed", row)

    status, body = call("GET", "/api/dcc/files", token=token)
    files = body.get("files", [])
    kept = next((f for f in files if f.get("transfer_id") == tid or f.get("name") == payload.filename(DATA)), None)
    if not check(kept is not None, "the file is kept on the server", files):
        return 1
    check(kept.get("name") == payload.filename(DATA), "kept under the offered name", kept.get("name"))
    check(kept.get("size") == len(DATA), "size matches", kept.get("size"))
    check(kept.get("crc_status") == "ok", "CRC32 in the name verified by Lurker", kept.get("crc_status"))

    status, blob = call("GET", f"/api/dcc/files/{kept['id']}/file", token=token, raw=True)
    check(status == 200 and payload.sha256_hex(blob) == payload.sha256_hex(DATA), "downloaded bytes match (SHA-256)", f"HTTP {status}, {len(blob)} bytes")

    call("POST", "/api/auth/logout", token=token)
    print("[drive] " + ("FAILED" if failed else "all assertions held"), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
