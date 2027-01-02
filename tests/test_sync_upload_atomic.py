#!/usr/bin/env python3
"""Regression tests for sync upload atomicity and limits (issue #1162)."""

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

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-sync-atomic-data-"))
SYNC_ROOT = Path(tempfile.mkdtemp(prefix="ethos-sync-atomic-root-"))
SECRET = "sync-atomic-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.main import app
from backend.services import path_scope, users_store

ADMIN = "ethostestadminatomic"
ALICE = "ethostestsyncaliceatomic"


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


def _record(username: str, role: str = "user") -> dict:
    return {
        "id": username,
        "username": username,
        "role": role,
        "status": "active",
        "created_at": "2026-01-01T00:00:00Z",
        "last_login": None,
        "source": "test",
        "api_key": "",
    }


def _home(username: str) -> str:
    return str(SYNC_ROOT / username)


def main() -> int:
    (SYNC_ROOT / ADMIN).mkdir(parents=True, exist_ok=True)
    (SYNC_ROOT / ALICE).mkdir(parents=True, exist_ok=True)
    path_scope.home_dir = _home
    users_store.save([_record(ADMIN, role="admin"), _record(ALICE)])
    client = TestClient(app, raise_server_exceptions=False)
    admin_headers = {"Authorization": f"Bearer {_token('admin', ADMIN)}"}

    target_dir = SYNC_ROOT / ADMIN / "uploads"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / "file.bin"

    # Test 1: successful upload creates file and removes .part
    part_path = str(target_path) + ".part"
    # Ensure clean state
    if target_path.exists():
        target_path.unlink()
    if os.path.exists(part_path):
        os.remove(part_path)

    resp = client.post("/api/sync/upload", params={"path": str(target_path)}, content=b"HELLO", headers=admin_headers)
    assert resp.status_code == 200, f"upload failed: {resp.status_code}"
    assert target_path.read_bytes() == b"HELLO", "content mismatch"
    assert not os.path.exists(part_path), ".part file should be removed after successful upload"
    print("PASS atomic upload removes .part")

    # Test 2: resume with offset uses .part and succeeds
    # First upload part
    resp = client.post("/api/sync/upload", params={"path": str(target_path)}, content=b"AAA", headers=admin_headers)
    assert resp.status_code == 200
    # Resume
    resp = client.post(
        "/api/sync/upload", params={"path": str(target_path), "offset": 3}, content=b"BBB", headers=admin_headers
    )
    assert resp.status_code == 200, f"resume failed: {resp.status_code}"
    assert target_path.read_bytes() == b"AAABBB", "resume content mismatch"
    assert not os.path.exists(part_path), ".part file should be removed after resume"
    print("PASS resume upload atomic")

    # Test 3: free space check returns 507 when disk is full
    from unittest.mock import patch
    import shutil as sh

    class FakeUsage:
        total = 1000
        used = 900
        free = 0

    with patch("shutil.disk_usage", return_value=FakeUsage()):
        resp = client.post(
            "/api/sync/upload", params={"path": str(target_path)}, content=b"X" * 10, headers=admin_headers
        )
        assert resp.status_code == 507, f"expected 507, got {resp.status_code}"
    print("PASS free space check returns 507")

    # Cleanup
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    shutil.rmtree(SYNC_ROOT, ignore_errors=True)
    print("All sync atomic tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
