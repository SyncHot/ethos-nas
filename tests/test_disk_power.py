#!/usr/bin/env python3
"""Disk power / spin-down API guard test (#659).

Boots a temporary instance and verifies CRUD, validation, quiet-hours logic
and persistence. No real disk control — tests the configuration layer only.
"""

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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "disk-power-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-disk-power-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402
config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import disk_power_service as svc  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(json.dumps({"sub": username, "username": username, "role": role, "exp": int(time.time()) + 3600, "iat": int(time.time())}).encode())
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "admin")
USER = _auth("user", "bob")


def main():
    # ── AuthZ ────────────────────────────────────────────────────────────
    r = client.get("/api/storage/disks/power/settings")
    check("no token → 401", r.status_code == 401, f"got {r.status_code}")

    r = client.get("/api/storage/disks/power/settings", headers=USER)
    check("non-admin → 403", r.status_code == 403, f"got {r.status_code}")

    r = client.get("/api/storage/disks/power/settings", headers=ADMIN)
    check("admin GET empty list", r.status_code == 200 and r.json().get("total") == 0, f"got {r.status_code} {r.json()}")

    # ── Validation ───────────────────────────────────────────────────────
    r = client.post("/api/storage/disks/power/settings", json={"disk_id": ""}, headers=ADMIN)
    check("missing disk_id → 422", r.status_code == 422, f"got {r.status_code}")

    r = client.post("/api/storage/disks/power/settings", json={"disk_id": "/dev/sda", "timeout_idle_minutes": 0}, headers=ADMIN)
    check("invalid timeout → 422", r.status_code == 422, f"got {r.status_code}")

    # ── Create ───────────────────────────────────────────────────────────
    r = client.post("/api/storage/disks/power/settings", json={
        "disk_id": "/dev/sda",
        "group": "hdd",
        "timeout_idle_minutes": 30,
        "quiet_start": "22:00",
        "quiet_end": "06:00",
        "enabled": True,
    }, headers=ADMIN)
    created = r.json() if r.status_code == 201 else {}
    check("create → 201 with id", r.status_code == 201 and created.get("id") and created.get("disk_id") == "/dev/sda", f"got {r.status_code} {created}")
    entry_id = created.get("id", "")

    # duplicate disk_id not allowed
    r = client.post("/api/storage/disks/power/settings", json={"disk_id": "/dev/sda", "timeout_idle_minutes": 10}, headers=ADMIN)
    check("duplicate disk_id → 400", r.status_code == 400, f"got {r.status_code}")

    r = client.get("/api/storage/disks/power/settings", headers=ADMIN)
    items = r.json().get("items", [])
    check("list contains created entry", any(e.get("id") == entry_id for e in items), f"got {items}")

    # ── Quiet hours logic (service level) ───────────────────────────────
    entry = svc.get_setting(entry_id)
    # 23:30 is inside quiet window 22:00-06:00
    from datetime import datetime, timezone
    dt_inside = datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc)
    dt_outside = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    check("quiet hours detected inside window", svc.is_quiet_now(entry, dt_inside), "")
    check("quiet hours not detected outside window", not svc.is_quiet_now(entry, dt_outside), "")

    check("should_spindown false inside quiet", not svc.should_spindown(entry, 60, dt_inside), "")
    check("should_spindown true outside quiet with idle", svc.should_spindown(entry, 60, dt_outside), "")

    # ── Update ───────────────────────────────────────────────────────────
    r = client.patch(f"/api/storage/disks/power/settings/{entry_id}", json={
        "disk_id": "/dev/sda",
        "timeout_idle_minutes": 45,
        "quiet_start": "22:00",
        "quiet_end": "06:00",
        "enabled": False,
    }, headers=ADMIN)
    updated = r.json() if r.status_code == 200 else {}
    check("patch updates timeout and enabled", r.status_code == 200 and updated.get("timeout_idle_minutes") == 45 and updated.get("enabled") is False, f"got {r.status_code} {updated}")

    # ── Persistence across restart ───────────────────────────────────────
    fresh = svc._STORE.load()
    check("entry persisted", any(e.get("id") == entry_id for e in fresh.get("entries", [])), f"store {fresh}")

    # ── Delete ────────────────────────────────────────────────────────────
    r = client.delete(f"/api/storage/disks/power/settings/{entry_id}", headers=ADMIN)
    check("delete → ok", r.status_code == 200 and r.json().get("ok") is True, f"got {r.status_code} {r.text}")

    r = client.get("/api/storage/disks/power/settings", headers=ADMIN)
    check("list empty after delete", r.json().get("total") == 0, f"got {r.json()}")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    sys.exit(code)