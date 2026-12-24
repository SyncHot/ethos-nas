#!/usr/bin/env python3
"""Regression tests for per-shared-folder storage quotas (#451).

Covers the quota policy store (json_store ``storage_quotas.json``), share
resolution (top-level directories under the shared roots), usage accounting
(symlinks excluded), the admin API surface (GET /api/storage/shares,
PUT /api/storage/shares/quota) and enforcement — a transfer that would push a
shared folder over its limit is refused with **409** on chunked init, simple
upload (pre-check and mid-stream) and copy.

The shared roots are repointed at a temp tree for the duration of the run:
``storage_quota.share_roots()`` reads ``path_scope.SHARED_ROOTS`` at call
time, so patching it is enough (same pattern as test_quotas.py).

Run:  .venv/bin/python tests/test_storage_quota.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-storage-quotas-data-"))
SHARE_ROOT = Path(tempfile.mkdtemp(prefix="ethos-storage-quotas-share-"))
SECRET = "storage-quotas-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.services import json_store, path_scope, storage_quota  # noqa: E402

ADMIN = "sqadmin"
PHOTOS = SHARE_ROOT / "photos"
PHOTOS.mkdir(parents=True)
(SHARE_ROOT / ".hidden").mkdir()  # hidden dirs are not shares
(SHARE_ROOT / "stray.txt").write_text("x")  # stray files are not shares

# Repoint the shared-root space at the temp tree — both storage_quota and
# path_scope.sanitize read SHARED_ROOTS at call time. Resolved so that
# realpath() inside share_of_path() matches the patched root even when /tmp
# is a symlink.
SHARE_ROOT = SHARE_ROOT.resolve()
PHOTOS = SHARE_ROOT / "photos"
_original_shared_roots = path_scope.SHARED_ROOTS
path_scope.SHARED_ROOTS = (str(SHARE_ROOT),)

KEY = f"{SHARE_ROOT.name}/photos"  # <root-name>/<folder>

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def _token(role: str, username: str = ADMIN) -> str:
    return _create_token("1", username, role)


def _json(response) -> dict:
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    return {}


def main() -> int:
    client = TestClient(app, raise_server_exceptions=False)
    admin = {"Authorization": f"Bearer {_token('admin')}"}
    plain = {"Authorization": f"Bearer {_token('user', 'sqplain')}"}

    try:
        # ── policy store ────────────────────────────────────────────────
        check("unset share quota is unlimited", storage_quota.get_quota(KEY) == 0)
        stored = storage_quota.set_quota(KEY, 1024, actor="test")
        check("set_quota returns the stored bytes", stored == 1024)
        check("quota persists through json_store", storage_quota.get_quota(KEY) == 1024)
        reloaded = json_store.get(DATA_DIR / "storage_quotas.json", dict, version=1).load()
        check("policy lives in storage_quotas.json", reloaded.get(KEY) == 1024)
        check("all_quotas lists explicit limits", storage_quota.all_quotas().get(KEY) == 1024)

        bad_keys: list[str] = ["", "nokey", "etc/passwd", f"{SHARE_ROOT.name}/../etc", f"{SHARE_ROOT.name}/"]
        for bad in bad_keys:
            try:
                storage_quota.set_quota(bad, 10)
                check(f"invalid key {bad!r} rejected", False, "no error raised")
            except ValueError:
                check(f"invalid key {bad!r} rejected", True)
        try:
            storage_quota.set_quota(f"{SHARE_ROOT.name}/ghost-folder", 10)
            check("quota for a missing folder is rejected", False, "no error raised")
        except ValueError:
            check("quota for a missing folder is rejected", True)

        bad_values: list[Any] = [-1, 1.5, True, "1024", 1024**6]  # wrong type/value or > 1 PiB
        for bad in bad_values:
            try:
                storage_quota.set_quota(KEY, bad)
                check(f"invalid quota {bad!r} rejected", False, "no error raised")
            except ValueError:
                check(f"invalid quota {bad!r} rejected", True)

        # ── share resolution ────────────────────────────────────────────
        _write(PHOTOS / "docs" / "report.txt", 300)
        outside = SHARE_ROOT.parent / "outside.bin"
        _write(outside, 5000)
        os.symlink(str(outside), PHOTOS / "link.bin")
        check("file inside a share resolves to its key", storage_quota.share_of_path(str(PHOTOS / "docs")) == KEY)
        check(
            "nested paths resolve to the top-level share", storage_quota.share_of_path(str(PHOTOS / "a" / "b")) == KEY
        )
        check("the shared root itself belongs to no share", storage_quota.share_of_path(str(SHARE_ROOT)) is None)
        check("hidden dirs are not shares", storage_quota.share_of_path(str(SHARE_ROOT / ".hidden" / "x")) is None)
        check("paths outside the roots have no share", storage_quota.share_of_path("/home/someone/x") is None)
        usage = storage_quota.usage(KEY)
        check("usage counts regular files, skips symlinks", usage == 300, f"got {usage}")
        outside.unlink(missing_ok=True)

        # ── listing ─────────────────────────────────────────────────────
        shares = storage_quota.list_shares()
        row = next((s for s in shares if s["key"] == KEY), None)
        check(
            "list_shares reports used + limit + percent",
            row is not None
            and row.get("used_bytes") == 300
            and row.get("limit_bytes") == 1024
            and row.get("percent") == 29.3,
            str(row),
        )
        check(
            "list_shares skips hidden dirs and stray files",
            all(not s["name"].startswith(".") and s["name"] != "stray.txt" for s in shares),
        )

        # ── enforcement: check_share / enforce_path ─────────────────────
        storage_quota.check_share(KEY, 700)  # 300 + 700 = 1000 ≤ 1024 → fits
        check("write within the limit passes", True)
        try:
            storage_quota.enforce_path(str(PHOTOS / "new.bin"), 800)  # 300 + 800 > 1024
            check("enforce_path beyond the limit raises", False, "no error raised")
        except storage_quota.ShareQuotaExceededError as exc:
            check(
                "enforce_path beyond the limit raises with a clear message",
                "share quota exceeded" in exc.detail.lower() and KEY in exc.detail,
                exc.detail[:120],
            )

        # ── API: listing is admin-only ──────────────────────────────────
        response = client.get("/api/storage/shares")
        check("shares listing without JWT is 401", response.status_code == 401, str(response.status_code))
        response = client.get("/api/storage/shares", headers=plain)
        check("shares listing is admin-only (403)", response.status_code == 403, str(response.status_code))
        response = client.get("/api/storage/shares", headers=admin)
        body = _json(response)
        listed = next((s for s in body.get("shares", []) if s["key"] == KEY), None)
        check(
            "admin listing returns the share with usage",
            response.status_code == 200 and listed is not None and listed.get("used_bytes") == 300,
            f"{response.status_code} {str(listed)[:120]}",
        )

        # ── API: setting the quota ──────────────────────────────────────
        response = client.put("/api/storage/shares/quota", headers=plain, json={"key": KEY, "limit_bytes": 10})
        check("non-admin cannot set a share quota (403)", response.status_code == 403, str(response.status_code))
        response = client.put("/api/storage/shares/quota", headers=admin, json={"key": "etc/passwd", "limit_bytes": 10})
        check("unknown root key is a 400", response.status_code == 400, str(response.status_code))
        response = client.put(
            "/api/storage/shares/quota", headers=admin, json={"key": f"{SHARE_ROOT.name}/ghost", "limit_bytes": 10}
        )
        check("missing folder is a 400", response.status_code == 400, str(response.status_code))
        response = client.put("/api/storage/shares/quota", headers=admin, json={"key": KEY, "limit_bytes": -5})
        check("negative quota is a 422", response.status_code == 422, str(response.status_code))
        response = client.put("/api/storage/shares/quota", headers=admin, json={"key": KEY, "limit_bytes": 1024})
        body = _json(response)
        check(
            "admin sets the quota via PUT",
            response.status_code == 200 and body.get("limit_bytes") == 1024,
            f"{response.status_code} {response.text[:120]}",
        )

        # ── enforcement: chunked init → 409 ─────────────────────────────
        response = client.post(
            "/api/files/chunked/init",
            headers=admin,
            json={"file_id": "sq-chunk", "filename": "chunk.bin", "dest_dir": str(PHOTOS), "total_size": 800},
        )
        check(
            "chunked init beyond the share limit is refused with 409",
            response.status_code == 409,
            str(response.status_code),
        )
        detail = _json(response).get("detail", "")
        check("409 carries a clear message", "share quota exceeded" in detail.lower(), detail[:120])

        # ── enforcement: simple upload → 409 (pre-check + mid-stream) ───
        response = client.post(
            f"/api/files/upload?path={PHOTOS}",
            headers=admin,
            files={"file": ("big.bin", b"x" * 800, "application/octet-stream")},
        )
        check(
            "upload beyond the share limit is refused with 409", response.status_code == 409, str(response.status_code)
        )
        check("refused upload leaves no file", not list(PHOTOS.glob("big.bin*")))
        # Mid-stream guard: limit above current usage, but usage + transfer > limit.
        storage_quota.set_quota(KEY, 300 + 100)
        response = client.post(
            f"/api/files/upload?path={PHOTOS}",
            headers=admin,
            files={"file": ("mid.bin", b"x" * 600, "application/octet-stream")},
        )
        check(
            "upload crossing the limit mid-stream is refused with 409",
            response.status_code == 409,
            str(response.status_code),
        )
        check("mid-stream refusal leaves no file", not list(PHOTOS.glob("mid.bin*")))

        # ── enforcement: copy → 409 ─────────────────────────────────────
        storage_quota.set_quota(KEY, 1024)
        src_dir = SHARE_ROOT.parent / "src"
        _write(src_dir / "payload.bin", 800)
        response = client.post(
            "/api/files/copy", headers=admin, json={"sources": [str(src_dir / "payload.bin")], "dest_dir": str(PHOTOS)}
        )
        check("copy beyond the share limit is refused with 409", response.status_code == 409, str(response.status_code))
        # A copy that fits still starts (300 + 400 = 700 ≤ 1024).
        _write(src_dir / "small.bin", 400)
        response = client.post(
            "/api/files/copy", headers=admin, json={"sources": [str(src_dir / "small.bin")], "dest_dir": str(PHOTOS)}
        )
        check(
            "copy within the share limit starts",
            response.status_code == 200 and _json(response).get("op_id"),
            f"{response.status_code} {response.text[:120]}",
        )

        # ── clearing the quota restores unlimited ───────────────────────
        storage_quota.set_quota(KEY, 0)
        check("setting 0 clears the entry", storage_quota.get_quota(KEY) == 0 and KEY not in storage_quota.all_quotas())
        response = client.post(
            "/api/files/chunked/init",
            headers=admin,
            json={"file_id": "sq-chunk2", "filename": "chunk.bin", "dest_dir": str(PHOTOS), "total_size": 5000},
        )
        check(
            "unlimited share accepts the upload session",
            response.status_code == 200,
            f"{response.status_code} {response.text[:120]}",
        )
    finally:
        path_scope.SHARED_ROOTS = _original_shared_roots
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        shutil.rmtree(SHARE_ROOT, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
