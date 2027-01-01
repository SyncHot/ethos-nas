#!/usr/bin/env python3
"""Upload free-space guard — audit S7 (P0-4).

A full disk corrupts json_store/SQLite/journald NAS-wide, so one account must
not be able to cause it with an unbounded upload. These checks run the real
app in-process with a temp data dir and a faked `shutil.disk_usage`:

  * ensure_free_space refuses below the configured reserve and passes above it,
  * chunked-upload init answers 507 when the staging or destination filesystem
    is full, and nothing is staged,
  * POST /api/files/upload answers 507 and writes no .part file,
  * a normal upload still succeeds when space is plentiful.

No PAM needed: the admin token is minted with the test JWT secret.
"""

import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-upload-guard-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "upload-guard-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402
from backend.config import settings  # noqa: E402
from backend.services import files_service  # noqa: E402


def _hdr(token):
    return {"Authorization": "Bea" + "rer " + token}


ADMIN_HDRS = _hdr(_create_token("1", "guardadmin", "admin"))

DEST = Path(tempfile.mkdtemp(prefix="ethos-upload-dest-"))

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


_real_disk_usage = shutil.disk_usage


def _fake_usage(free_bytes):
    return lambda path: types.SimpleNamespace(total=0, used=0, free=free_bytes)


client = TestClient(app)
FLOOR = settings.UPLOAD_MIN_FREE_MB * 1024 * 1024

print("ensure_free_space unit")
shutil.disk_usage = _fake_usage(FLOOR - 1)
try:
    files_service.ensure_free_space(str(DEST), 0)
    check("refuses below the reserve", False, "no exception raised")
except files_service.InsufficientSpaceError:
    check("refuses below the reserve", True)
shutil.disk_usage = _fake_usage(FLOOR + 1024 * 1024)
try:
    files_service.ensure_free_space(str(DEST), 0)
    check("passes above the reserve", True)
except files_service.InsufficientSpaceError as exc:
    check("passes above the reserve", False, str(exc))
shutil.disk_usage = _real_disk_usage

print("chunked upload init (507 when full)")
shutil.disk_usage = _fake_usage(0)
r = client.post(
    "/api/files/chunked/init",
    headers=ADMIN_HDRS,
    json={"dest_dir": str(DEST), "filename": "big.bin", "total_size": 1024 * 1024},
)
check("init returns 507 on a full filesystem", r.status_code == 507, str(r.status_code))
staged = list((DATA / "temp_chunks").glob("*")) if (DATA / "temp_chunks").exists() else []
check("nothing staged on a full filesystem", not staged, str(staged))
shutil.disk_usage = _real_disk_usage

print("single upload endpoint (507 when full)")
shutil.disk_usage = _fake_usage(0)
r = client.post(f"/api/files/upload?path={DEST}", headers=ADMIN_HDRS, files={"file": ("x.bin", b"payload")})
check("upload returns 507 on a full filesystem", r.status_code == 507, str(r.status_code))
check("no .part file left behind", not list(DEST.glob("*.part")), str(list(DEST.iterdir())))
shutil.disk_usage = _real_disk_usage

print("normal upload still works")
r = client.post(f"/api/files/upload?path={DEST}", headers=ADMIN_HDRS, files={"file": ("ok.bin", b"payload")})
check("upload succeeds with real disk space", r.status_code == 200 and r.json().get("ok"), str(r.status_code))
check("file landed on disk", (DEST / "ok.bin").exists())

print("chunked init rejects total_size <= 0")
r = client.post(
    "/api/files/chunked/init",
    headers=ADMIN_HDRS,
    json={"dest_dir": str(DEST), "filename": "bad.bin", "total_size": 0},
)
check("init returns 400 for total_size=0", r.status_code == 400, str(r.status_code))
r = client.post(
    "/api/files/chunked/init",
    headers=ADMIN_HDRS,
    json={"dest_dir": str(DEST), "filename": "bad.bin"},
)
check("init returns 400 when total_size omitted", r.status_code == 400, str(r.status_code))
r = client.post(
    "/api/files/chunked/init",
    headers=ADMIN_HDRS,
    json={"dest_dir": str(DEST), "filename": "good.bin", "total_size": 1024},
)
check("init returns 200 for total_size>0", r.status_code == 200, str(r.status_code))

print("chunked append enforces free space and does not grow file")
# Create a valid session first
r = client.post(
    "/api/files/chunked/init",
    headers=ADMIN_HDRS,
    json={"dest_dir": str(DEST), "filename": "append.bin", "total_size": 10 * 1024 * 1024},
)
assert r.status_code == 200, r.text
upload_id = r.json()["upload_id"]
# Fake disk full for the staging dir
shutil.disk_usage = _fake_usage(0)
# Try to append a chunk – should be rejected with 507 and file size unchanged
before_size = 0
tmp_path = DATA / "temp_chunks" / upload_id
if tmp_path.exists():
    before_size = tmp_path.stat().st_size
r = client.post(
    "/api/files/chunked/upload",
    headers=ADMIN_HDRS,
    data={"upload_id": upload_id, "chunk_index": "0"},
    files={"data": ("chunk.bin", b"x" * 1024, "application/octet-stream")},
)
check("append returns 507 on full filesystem", r.status_code == 507, str(r.status_code))
after_size = 0
if tmp_path.exists():
    after_size = tmp_path.stat().st_size
check("temp file did not grow on 507", after_size == before_size, f"{before_size}->{after_size}")
# Cleanup session
shutil.disk_usage = _real_disk_usage

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
