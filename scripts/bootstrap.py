#!/usr/bin/env python3
"""cn-irc first-run bootstrap — idempotent, standard library only.

1. While the instance has no users, create the admin from LURKER_ADMIN_USER /
   LURKER_ADMIN_PASSWORD (.env). Lurker's first-run wizard gives the admin
   role to whoever reaches a fresh instance first, so this runs over kaiser's
   loopback before any LAN or tailnet route exists.
2. Grant that account DCC chat + receive (Admin → DCC; both are off for every
   account until an admin turns them on). Send stays off: Mullvad forwards no
   inbound ports, so an active send cannot work.

Re-running is safe: an existing instance is left alone, and when the .env
password no longer signs in (changed in the UI, or replaced by a passkey) the
grant check is skipped with a warning instead of failing.

  scripts/bootstrap.py                 on kaiser, from the repo directory
  LURKER_URL=http://host:8015 ...      to point it somewhere else (test/)
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("LURKER_URL", "http://127.0.0.1:8015").rstrip("/")
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")


def env_get(key):
    if os.environ.get(key):
        return os.environ[key]
    try:
        with open(ENV_FILE, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].rstrip("\n")
    except OSError:
        pass
    return ""


def call(method, path, body=None, token=None):
    """Return (status, parsed JSON or {})."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {}


def log(msg):
    print(f"[bootstrap] {msg}", flush=True)


def main():
    user = env_get("LURKER_ADMIN_USER")
    password = env_get("LURKER_ADMIN_PASSWORD")
    if not user or not password:
        log("LURKER_ADMIN_USER / LURKER_ADMIN_PASSWORD are empty in .env — nothing to do")
        return 1

    status, body = call("GET", "/api/auth/setup-status")
    if status != 200:
        log(f"setup-status answered HTTP {status} — is Lurker up on {BASE}?")
        return 1

    if body.get("needsSetup"):
        status, body = call("POST", "/api/auth/setup/password", {"username": user, "password": password})
        if status != 200:
            log(f"creating the admin failed: HTTP {status} {body.get('error', '')}")
            return 1
        log(f"created admin '{user}' (first user of the instance)")
    else:
        log("instance already has users — admin creation skipped")

    status, body = call("POST", "/api/auth/login/token", {"username": user, "password": password})
    if status != 200:
        log(f"WARNING: cannot sign in as '{user}' with the .env password (HTTP {status}). "
            "Changed in the UI, or passkey-only? Check Admin → DCC by hand; "
            "break-glass is `npm run recovery-link` (README).")
        return 0
    token = body["token"]
    try:
        status, body = call("GET", "/api/admin/dcc", token=token)
        if status != 200:
            log(f"WARNING: GET /api/admin/dcc answered HTTP {status} — is '{user}' an admin?")
            return 0
        if not body.get("enabled"):
            log("WARNING: the instance reports DCC disabled (LURKER_DCC_ENABLED) — check docker-compose.yml")
        me = next((u for u in body.get("users", []) if u.get("username") == user), None)
        if me is None:
            log(f"WARNING: '{user}' is not in the DCC user list")
            return 0
        if me.get("chat") and me.get("receive"):
            log(f"DCC chat + receive already granted to '{user}' (directory {body.get('directory')})")
        else:
            status, out = call("PUT", f"/api/admin/dcc/users/{me['id']}", {"chat": True, "receive": True}, token=token)
            if status != 200:
                log(f"granting DCC failed: HTTP {status} {out.get('error', '')}")
                return 1
            log(f"granted DCC chat + receive to '{user}' (directory {body.get('directory')})")
    finally:
        call("POST", "/api/auth/logout", token=token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
