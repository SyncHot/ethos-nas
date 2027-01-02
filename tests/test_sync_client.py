#!/usr/bin/env python3
"""Tests for sync client API (ticket #674)."""

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-sync-client-data-"))
SECRET = "sync-client-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.main import app
from backend.services import sync_client_service


def _token(role="admin", username="admin"):
    def encode(data):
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
    sig = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


client = TestClient(app, raise_server_exceptions=False)
headers = {"Authorization": f"Bearer {_token()}"}


def main():
    # reset state
    sync_client_service.save_state({"jobs": [], "pairing_code": None, "paired_devices": []})

    # status must NOT create demo job (no side effects)
    r = client.get("/api/sync/client/status", headers=headers)
    assert r.status_code == 200
    data = r.json()
    assert "jobs" in data
    assert data["jobs"] == [], "GET /status must not create demo job"
    print("PASS status without side effects")

    # create a job for further tests (admin allowed paths)
    r = client.post(
        "/api/sync/client/jobs",
        headers=headers,
        json={"name": "test", "source_path": "/mnt/src", "target_path": "/home/admin/dst"},
    )
    assert r.status_code == 200
    job_id = r.json()["job"]["id"]
    print("PASS create job")

    # pause
    r = client.post("/api/sync/client/pause", headers=headers, json={"job_id": job_id, "paused": True})
    assert r.status_code == 200
    assert r.json()["paused"] is True
    print("PASS pause")

    # selective sync
    r = client.get(f"/api/sync/client/selective/{job_id}", headers=headers)
    assert r.status_code == 200
    assert r.json()["job_id"] == job_id
    print("PASS selective get")

    r = client.post("/api/sync/client/selective", headers=headers, json={"job_id": job_id, "excludes": ["/tmp/skip"]})
    assert r.status_code == 200
    assert r.json()["excludes"] == ["/tmp/skip"]
    print("PASS selective update")

    # pairing - code should be None initially (no hardcoded)
    r = client.get("/api/sync/client/pairing", headers=headers)
    assert r.status_code == 200
    assert r.json()["pairing_code"] is None, "pairing code must not be hardcoded"
    print("PASS pairing code is None")

    # rotate pairing code
    r = client.post("/api/sync/client/pairing/rotate", headers=headers)
    assert r.status_code == 200
    code = r.json()["pairing_code"]
    assert code is not None and code.startswith("ETHOS-"), "rotated code must be generated"
    assert code != "ETHOS-1234", "code must not be hardcoded"
    print("PASS pairing rotate generates random code")

    r = client.post(
        "/api/sync/client/pair", headers=headers, json={"device_id": "dev1", "device_name": "Laptop", "code": code}
    )
    assert r.status_code == 200
    print("PASS pair device with rotated code")

    # non-admin must be forbidden
    user_headers = {"Authorization": f"Bearer {_token(role='user', username='bob')}"}
    r = client.get("/api/sync/client/status", headers=user_headers)
    assert r.status_code == 403, "non-admin should get 403"
    print("PASS non-admin forbidden")

    print("All sync client tests passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        import shutil

        shutil.rmtree(DATA_DIR, ignore_errors=True)
