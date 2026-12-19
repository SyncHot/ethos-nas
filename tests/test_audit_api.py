#!/usr/bin/env python3
"""Audit Log API (#147) — admin-only trail of logins, deletions and sharing.

Boots its own instance with a temporary DATA_DIR (like test_sharing_api.py):
  - GET /api/audit requires a JWT and an admin account (401 / 403),
  - events are written by the auth, files and sharing services,
  - filters (user / action / q) work,
  - the store is capped and aged out (retention sweep).

Run: .venv/bin/python tests/test_audit_api.py
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "audit-api-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-audit-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import audit_service, files_service, sharing_service, users_store  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "admin")


def main():
    users_store.save(
        [
            {"id": "1", "username": "admin", "password_hash": "x", "role": "admin", "status": "active"},
            {"id": "2", "username": "audit-viewer", "password_hash": "x", "role": "user", "status": "active"},
        ]
    )

    # ── AuthZ: JWT + admin only ─────────────────────────────────────────────
    r = client.get("/api/audit")
    check("no token → 401", r.status_code == 401, f"got {r.status_code}")

    r = client.get("/api/audit", headers=_auth("user", "audit-viewer"))
    check("non-admin → 403", r.status_code == 403, f"got {r.status_code}")

    r = client.get("/api/audit", headers=ADMIN)
    body = r.json() if r.status_code == 200 else {}
    check(
        "admin → 200 with list envelope",
        r.status_code == 200 and {"events", "total", "limit", "offset"} <= set(body),
        f"got {r.status_code} {body}",
    )

    # ── Login failure hook (PAM rejects the wrong password) ────────────────
    r = client.post("/api/auth/login", json={"username": "audit-viewer", "password": "definitely-wrong"})
    check("failed login rejected", r.status_code in (401, 403), f"got {r.status_code}")
    r = client.get("/api/audit?action=login_failed&user=audit-viewer", headers=ADMIN)
    events = r.json().get("events", [])
    check(
        "failed login recorded (no password in detail)",
        len(events) >= 1 and all("definitely-wrong" not in str(e.get("detail", "")) for e in events),
        f"events={events}",
    )

    # ── Sharing hooks: create + revoke ──────────────────────────────────────
    sharing_service.upsert_grant("audit-viewer", "folder", "/tmp/audit-share-target", recipients=["admin"])
    r = client.get("/api/audit?action=share_create&user=audit-viewer", headers=ADMIN)
    check("share create recorded", r.json().get("total", 0) >= 1, f"got {r.json()}")

    grants = sharing_service.list_outgoing("audit-viewer")
    gid = grants[0]["id"] if grants else ""
    sharing_service.delete_grant(gid, "audit-viewer")
    r = client.get("/api/audit?action=share_revoke&user=audit-viewer", headers=ADMIN)
    check("share revoke recorded", r.json().get("total", 0) >= 1, f"got {r.json()}")

    # ── File deletion hook (hard delete worker → batched audit event) ──────
    victim = Path(_tmp) / "audit-delete-me.txt"
    victim.write_text("x")
    op_id = asyncio.run(files_service.start_hard_delete_operation([str(victim)]))
    deadline = time.monotonic() + 10
    op = {}
    while time.monotonic() < deadline:
        op = files_service.get_file_op(op_id) or {}
        if op.get("status") in ("done", "error"):
            break
        time.sleep(0.1)
    r = client.get("/api/audit?action=file_delete&target=audit-delete-me.txt", headers=ADMIN)
    check("hard delete recorded", r.json().get("total", 0) >= 1, f"got {r.json()} op={op}")

    # ── Filters ─────────────────────────────────────────────────────────────
    r = client.get("/api/audit?q=share", headers=ADMIN)
    all_share = all(
        "share" in (str(e.get("action", "")) + str(e.get("target", "")) + str(e.get("detail", ""))).lower()
        for e in r.json().get("events", [])
    )
    check("q filter matches only relevant events", r.status_code == 200 and all_share, f"got {r.json()}")

    r = client.get("/api/audit?limit=1", headers=ADMIN)
    body = r.json()
    check(
        "limit honoured with total echoed",
        len(body.get("events", [])) == 1 and body.get("total", 0) >= 1 and body.get("limit") == 1,
        f"got {body}",
    )

    # ── Cap + retention sweep ───────────────────────────────────────────────
    original_max = audit_service.MAX_EVENTS
    try:
        audit_service.MAX_EVENTS = 20
        for i in range(30):
            audit_service.record("login", user=f"u{i}", target="session")
        r = client.get("/api/audit?limit=0", headers=ADMIN)
        check("store capped at MAX_EVENTS", r.json().get("total", 0) <= 20, f"got {r.json().get('total')}")
    finally:
        audit_service.MAX_EVENTS = original_max

    audit_service.record("login", user="old-user", target="session")
    # Age one event past the retention window and sweep it out.
    store = audit_service._STORE.load()
    aged = False
    for e in store.get("events", []):
        if e.get("user") == "old-user":
            e["ts"] = "2020-01-01T00:00:00+00:00"
            aged = True
    if aged:
        audit_service._STORE.save(store)
        removed = audit_service.sweep()
        r = client.get("/api/audit?user=old-user", headers=ADMIN)
        check(
            "retention sweep removes aged events",
            removed >= 1 and r.json().get("total", 0) == 0,
            f"removed={removed}",
        )
    else:
        check("retention sweep removes aged events", False, "could not age an event")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    sys.exit(code)
