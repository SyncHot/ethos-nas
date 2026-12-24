#!/usr/bin/env python3
"""Happy-path tests for the /api/sync protocol (ethos-moments photo backup).

Covers all six endpoints of `backend/routers/sync.py` — mkdir (idempotent),
stat, list, upload (streaming + resume via ?offset=N), atomic rename and
best-effort delete — plus the path_scope restriction for a non-admin account
(writes outside own home / /mnt / /media must be rejected with 403).

Boots the app in-process with a throwaway DATA_DIR and a temporary "NAS root"
so no real account or file is touched.

Run: .venv/bin/python tests/test_sync_api.py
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

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-sync-data-"))
SYNC_ROOT = Path(tempfile.mkdtemp(prefix="ethos-sync-root-"))
SECRET = "sync-api-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import path_scope, users_store  # noqa: E402

ADMIN = "ethostestadmin"
ALICE = "ethostestsyncalice"
BOB = "ethostestsyncbob"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if ok is False and detail else ""))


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
    for name in (ADMIN, ALICE, BOB):
        (SYNC_ROOT / name).mkdir(parents=True, exist_ok=True)

    # Path scope is patched so the temporary root behaves like /home for these
    # synthetic accounts (same pattern as tests/test_sharing_api.py).
    path_scope.home_dir = _home

    users_store.save([_record(ADMIN, role="admin"), _record(ALICE), _record(BOB)])

    client = TestClient(app, raise_server_exceptions=False)
    admin = {"Authorization": f"Bearer {_token('admin', ADMIN)}"}
    alice = {"Authorization": f"Bearer {_token('user', ALICE)}"}

    try:
        alice_photos = SYNC_ROOT / ALICE / "photos"

        # ── mkdir (idempotent) ───────────────────────────────────────────
        response = client.post("/api/sync/mkdir", json={"path": str(alice_photos / "trip")}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check("mkdir creates a directory tree", response.status_code == 200 and body.get("created") is True, str(body))
        check("mkdir created the path on disk", (alice_photos / "trip").is_dir())
        response = client.post("/api/sync/mkdir", json={"path": str(alice_photos / "trip")}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "mkdir is idempotent for an existing dir",
            response.status_code == 200 and body.get("created") is False,
            str(body),
        )

        # ── stat ─────────────────────────────────────────────────────────
        sample = alice_photos / "trip" / "one.jpg"
        sample.write_bytes(b"JPEGDATA")
        response = client.get("/api/sync/stat", params={"path": str(sample)}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "stat returns {exists, is_dir, size} for a file",
            response.status_code == 200 and body == {"exists": True, "is_dir": False, "size": 8},
            str(body),
        )
        response = client.get("/api/sync/stat", params={"path": str(alice_photos / "trip")}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "stat reports is_dir for a directory",
            response.status_code == 200 and body.get("exists") is True and body.get("is_dir") is True,
            str(body),
        )
        response = client.get("/api/sync/stat", params={"path": str(alice_photos / "missing")}, headers=admin)
        check("stat answers 404 for a missing path", response.status_code == 404, str(response.status_code))

        # ── list ─────────────────────────────────────────────────────────
        (alice_photos / "trip" / "two.jpg").write_bytes(b"xx")
        response = client.get("/api/sync/list", params={"dir": str(alice_photos / "trip")}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "list returns sorted entry names",
            response.status_code == 200 and body.get("names") == ["one.jpg", "two.jpg"],
            str(body),
        )
        response = client.get("/api/sync/list", params={"dir": str(alice_photos / "missing")}, headers=admin)
        check("list answers 404 for a missing directory", response.status_code == 404, str(response.status_code))

        # ── upload (streaming + resume via offset) ───────────────────────
        target = alice_photos / "trip" / "big.bin"
        response = client.post("/api/sync/upload", params={"path": str(target)}, content=b"AAAA", headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check("upload writes the request body", response.status_code == 200 and body.get("size") == 4, str(body))
        check("upload content lands on disk", target.read_bytes() == b"AAAA")

        # Resume: existing file is exactly 4 bytes, append the suffix at offset 4.
        response = client.post(
            "/api/sync/upload", params={"path": str(target), "offset": 4}, content=b"BBBB", headers=admin
        )
        body = response.json() if response.status_code == 200 else {}
        check(
            "upload resumes at ?offset=N",
            response.status_code == 200 and body.get("size") == 8 and target.read_bytes() == b"AAAABBBB",
            str(body),
        )

        # Wrong offset (file is 8 bytes, not 4) must be rejected.
        response = client.post(
            "/api/sync/upload", params={"path": str(target), "offset": 2}, content=b"CCCC", headers=admin
        )
        check(
            "upload rejects a mismatched resume offset with 409", response.status_code == 409, str(response.status_code)
        )
        check("rejected resume leaves the file untouched", target.read_bytes() == b"AAAABBBB")

        # Missing destination directory must be rejected.
        response = client.post(
            "/api/sync/upload",
            params={"path": str(alice_photos / "missing" / "x.bin")},
            content=b"x",
            headers=admin,
        )
        check(
            "upload rejects a missing parent directory with 409", response.status_code == 409, str(response.status_code)
        )

        # ── rename (atomic) ──────────────────────────────────────────────
        renamed = alice_photos / "trip" / "renamed.bin"
        response = client.post("/api/sync/rename", json={"from": str(target), "to": str(renamed)}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "rename moves the file atomically",
            response.status_code == 200 and not target.exists() and renamed.read_bytes() == b"AAAABBBB",
            str(body),
        )
        response = client.post(
            "/api/sync/rename", json={"from": str(alice_photos / "missing"), "to": str(renamed)}, headers=admin
        )
        check("rename answers 404 for a missing source", response.status_code == 404, str(response.status_code))

        # ── delete (best-effort) ─────────────────────────────────────────
        response = client.delete(
            "/api/sync/delete", params={"path": str(alice_photos / "never-existed")}, headers=admin
        )
        body = response.json() if response.status_code == 200 else {}
        check(
            "delete of a missing path is not an error",
            response.status_code == 200 and body.get("deleted") is False,
            str(body),
        )
        response = client.delete("/api/sync/delete", params={"path": str(renamed)}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "delete removes a file",
            response.status_code == 200 and body.get("deleted") is True and not renamed.exists(),
            str(body),
        )
        response = client.delete("/api/sync/delete", params={"path": str(alice_photos / "trip")}, headers=admin)
        body = response.json() if response.status_code == 200 else {}
        check(
            "delete removes a whole directory tree",
            response.status_code == 200 and body.get("deleted") is True and not (alice_photos / "trip").exists(),
            str(body),
        )

        # ── path_scope for a non-admin account ───────────────────────────
        bob_home = SYNC_ROOT / BOB
        response = client.post("/api/sync/mkdir", json={"path": str(alice_photos)}, headers=alice)
        check("non-admin may write inside own home", response.status_code == 200, str(response.status_code))

        response = client.post("/api/sync/mkdir", json={"path": str(bob_home / "x")}, headers=alice)
        check(
            "non-admin mkdir outside own home is rejected with 403",
            response.status_code == 403,
            str(response.status_code),
        )
        check("rejected mkdir did not create anything", not (bob_home / "x").exists())

        response = client.post(
            "/api/sync/upload", params={"path": str(bob_home / "leak.bin")}, content=b"x", headers=alice
        )
        check(
            "non-admin upload outside own home is rejected with 403",
            response.status_code == 403,
            str(response.status_code),
        )

        response = client.get("/api/sync/stat", params={"path": "/etc/hostname"}, headers=alice)
        check(
            "non-admin stat outside allowed roots is rejected with 403",
            response.status_code == 403,
            str(response.status_code),
        )

        response = client.post(
            "/api/sync/rename",
            json={"from": str(alice_photos), "to": str(bob_home / "stolen")},
            headers=alice,
        )
        check(
            "non-admin rename across homes is rejected with 403", response.status_code == 403, str(response.status_code)
        )

        response = client.delete("/api/sync/delete", params={"path": str(bob_home)}, headers=alice)
        check(
            "non-admin delete outside own home is rejected with 403",
            response.status_code == 403,
            str(response.status_code),
        )
        check("bob's home survived the attack", bob_home.is_dir())
    finally:
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        shutil.rmtree(SYNC_ROOT, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:")
        for name in failed:
            print(f"  - {name}")
        return 1
    print("sync API happy-path tests OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
