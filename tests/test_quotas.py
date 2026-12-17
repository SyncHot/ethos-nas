#!/usr/bin/env python3
"""Regression tests for per-user storage quotas (#156).

Covers the quota policy store (json_store), usage accounting (home + trash,
symlinks excluded), the users API surface (PATCH quota_bytes, listing, the
admin /usage endpoint) and enforcement on upload / chunked init / copy.

Like test_users_api.py the root account helper is never touched — accounts are
seeded straight into users.json and home directories live in a temp tree that
path_scope is repointed at for the duration of the run.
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
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-quotas-data-"))
HOME_ROOT = Path(tempfile.mkdtemp(prefix="ethos-quotas-home-"))
SECRET = "quotas-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import json_store, path_scope, quota_service, trash_service, users_store  # noqa: E402

ADMIN = "quotasadmin"
ALICE = "quotasalice"

# Repoint the quota-scoped home space at the temp tree: owner_of_path() reads
# both attributes at call time, so patching them is enough.
HOMES = {name: HOME_ROOT / name for name in (ADMIN, ALICE)}
for _home in HOMES.values():
    _home.mkdir(parents=True, exist_ok=True)

_original_home_dir = path_scope.home_dir
_original_home_prefix = path_scope.HOME_PREFIX
path_scope.home_dir = lambda username: str(HOMES[username]) if username in HOMES else _original_home_dir(username)
path_scope.HOME_PREFIX = str(HOME_ROOT)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str = ADMIN) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": "1",
                "username": username,
                "role": role,
                "e": 0,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def main() -> int:
    users_store.save(
        [
            {
                "id": "1",
                "username": ADMIN,
                "role": "admin",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "last_login": None,
                "source": "test",
                "api_key": "",
            },
            {
                "id": "2",
                "username": ALICE,
                "role": "user",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "last_login": None,
                "source": "test",
                "api_key": "",
            },
        ]
    )

    client = TestClient(app, raise_server_exceptions=False)
    admin = {"Authorization": f"Bearer {_token('admin')}"}
    plain = {"Authorization": f"Bearer {_token('user', 'quotasplain')}"}

    try:
        # ── policy store ────────────────────────────────────────────────
        check("unset quota is unlimited", quota_service.get_quota(ALICE) == 0)
        quota_service.set_quota(ALICE, 1024, actor="test")
        check("quota persists through json_store", quota_service.get_quota(ALICE) == 1024)
        reloaded = json_store.get(DATA_DIR / "quotas.json", dict, version=1).load()
        check("policy lives in quotas.json", reloaded.get(ALICE) == 1024)
        bad_values: list[Any] = [-1, 1.5, True, "1024"]  # deliberately wrong types/values
        for bad in bad_values:
            try:
                quota_service.set_quota(ALICE, bad)
                check(f"invalid quota {bad!r} rejected", False, "no error raised")
            except ValueError:
                check(f"invalid quota {bad!r} rejected", True)
        quota_service.set_quota(ALICE, 0)
        after_zero = json_store.get(DATA_DIR / "quotas.json", dict, version=1).load()
        check(
            "setting 0 removes the entry (unlimited)",
            quota_service.get_quota(ALICE) == 0 and ALICE not in after_zero,
            str(after_zero),
        )

        # ── usage accounting ────────────────────────────────────────────
        _write(HOMES[ALICE] / "docs" / "report.txt", 300)
        # Resolve the namespace path without create=True: the namespace marker
        # file would add a few bytes of metadata and make the expectation fuzzy.
        trash_dir = trash_service.namespace_dir(ALICE)
        trash_dir.mkdir(parents=True, exist_ok=True)
        _write(trash_dir / "old.bin", 200)
        big_elsewhere = HOME_ROOT.parent / "quotas-outside.bin"
        _write(big_elsewhere, 5000)
        os.symlink(str(big_elsewhere), HOMES[ALICE] / "link.bin")
        usage = quota_service.usage(ALICE)
        # 300 (home file) + 200 (trash) — the 5000-byte symlink target is skipped.
        check("usage counts home + trash, skips symlinks", usage == 500, f"got {usage}")
        big_elsewhere.unlink(missing_ok=True)

        # ── owner resolution ────────────────────────────────────────────
        check("home path resolves to its owner", quota_service.owner_of_path(str(HOMES[ALICE] / "docs")) == ALICE)
        check("DATA_DIR/temp paths have no owner", quota_service.owner_of_path(str(DATA_DIR / "x")) is None)
        check("/mnt has no owner (no volume quotas)", quota_service.owner_of_path("/mnt/share/file") is None)

        # ── users API: PATCH + listing ──────────────────────────────────
        response = client.patch(f"/api/users/{ALICE}", headers=plain, json={"quota_bytes": 10})
        check("non-admin cannot set a quota", response.status_code == 403, str(response.status_code))
        response = client.patch("/api/users/ghostuser", headers=admin, json={"quota_bytes": 10})
        check("unknown account is a 404", response.status_code == 404, str(response.status_code))
        response = client.patch(f"/api/users/{ALICE}", headers=admin, json={"quota_bytes": -5})
        check("negative quota is a 422", response.status_code == 422, str(response.status_code))
        response = client.patch(f"/api/users/{ALICE}", headers=admin, json={"quota_bytes": 1000})
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        check(
            "admin sets the quota via PATCH",
            response.status_code == 200 and body.get("quota_bytes") == 1000,
            f"{response.status_code} {response.text[:120]}",
        )
        response = client.get("/api/users", headers=admin)
        listing = response.json() if response.status_code == 200 else {}
        alice = next((u for u in listing.get("users", []) if u["username"] == ALICE), None)
        check("listing returns quota_bytes", alice is not None and alice.get("quota_bytes") == 1000)

        # ── usage endpoint ──────────────────────────────────────────────
        response = client.get("/api/users/usage", headers=plain)
        check("usage endpoint is admin-only", response.status_code == 403, str(response.status_code))
        response = client.get("/api/users/usage", headers=admin)
        usage_body = response.json() if response.status_code == 200 else {}
        row = next((u for u in usage_body.get("users", []) if u["username"] == ALICE), None)
        check(
            "usage endpoint reports used + quota",
            row is not None and row.get("used_bytes") == 500 and row.get("quota_bytes") == 1000,
            str(row),
        )

        # ── enforcement: upload ─────────────────────────────────────────
        alice_dir = HOMES[ALICE] / "uploads"
        alice_dir.mkdir(exist_ok=True)
        response = client.post(
            f"/api/files/upload?path={alice_dir}", headers=admin, files={"file": ("small.txt", b"hello", "text/plain")}
        )
        check(
            "upload within quota succeeds", response.status_code == 200, f"{response.status_code} {response.text[:120]}"
        )
        # Alice now has 500 + 5 = 505 of 1000 bytes; a 600-byte file must fail.
        response = client.post(
            f"/api/files/upload?path={alice_dir}",
            headers=admin,
            files={"file": ("big.bin", b"x" * 600, "application/octet-stream")},
        )
        check("upload beyond quota is refused with 413", response.status_code == 413, str(response.status_code))
        detail = (
            response.json().get("detail", "")
            if response.headers.get("content-type", "").startswith("application/json")
            else ""
        )
        check("413 carries a clear message", "quota" in detail.lower() and ALICE in detail, detail[:120])
        check("refused upload leaves no file", not (alice_dir / "big.bin").exists())
        check("usage grew with the accepted upload", quota_service.usage(ALICE) == 505, str(quota_service.usage(ALICE)))

        # ── enforcement: chunked init ───────────────────────────────────
        response = client.post(
            "/api/files/chunked/init",
            headers=admin,
            json={"file_id": "quota-chunk", "filename": "chunk.bin", "dest_dir": str(alice_dir), "total_size": 600},
        )
        check("chunked init beyond quota is refused with 413", response.status_code == 413, str(response.status_code))

        # ── enforcement: copy ───────────────────────────────────────────
        src_dir = HOME_ROOT / "src"
        _write(src_dir / "payload.bin", 600)
        response = client.post(
            "/api/files/copy",
            headers=admin,
            json={"sources": [str(src_dir / "payload.bin")], "dest_dir": str(alice_dir)},
        )
        check("copy beyond quota is refused with 413", response.status_code == 413, str(response.status_code))
        # A copy that fits still works (505 + 400 = 905 ≤ 1000).
        _write(src_dir / "small.bin", 400)
        response = client.post(
            "/api/files/copy", headers=admin, json={"sources": [str(src_dir / "small.bin")], "dest_dir": str(alice_dir)}
        )
        check(
            "copy within quota starts",
            response.status_code == 200 and response.json().get("op_id"),
            str(response.status_code),
        )

        # ── unlimited accounts are never blocked ────────────────────────
        quota_service.set_quota(ADMIN, 0)
        admin_dir = HOMES[ADMIN] / "dump"
        admin_dir.mkdir(exist_ok=True)
        _write(src_dir / "huge.bin", 4096)
        response = client.post(
            "/api/files/copy", headers=admin, json={"sources": [str(src_dir / "huge.bin")], "dest_dir": str(admin_dir)}
        )
        check("unlimited account copy is not blocked", response.status_code == 200, str(response.status_code))
    finally:
        path_scope.home_dir = _original_home_dir
        path_scope.HOME_PREFIX = _original_home_prefix
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        shutil.rmtree(HOME_ROOT, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
