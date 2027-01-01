#!/usr/bin/env python3
"""Chunked upload guard — audit S7 / #1171.

Behavioral tests for chunked upload budget enforcement:
  * init rejects total_size <= 0 with 400
  * append_chunk enforces ensure_free_space(tmp_dir, len(data)) -> 507
  * append_chunk enforces session size limit -> 400/413 and cleans staging
  * loop append over limit does not grow temp file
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

from fastapi.testclient import TestClient
from backend.routers.auth import _create_token
from backend.main import app

def _hdr(token):
    return {"Authorization": "Bearer " + token}

ADMIN_HDRS = _hdr(_create_token("1", "guardadmin", "admin"))
DEST = Path(tempfile.mkdtemp(prefix="ethos-upload-dest-"))

client = TestClient(app)
results = []

def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' — '+detail if not ok else ''}")

print("init rejects total_size <= 0")
r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "a.bin", "total_size": 0})
check("init total_size=0 -> 400", r.status_code == 400, f"got {r.status_code}")

r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "b.bin"})
check("init missing total_size -> 400", r.status_code == 400, f"got {r.status_code}")

print("init accepts total_size > 0")
r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "c.bin", "total_size": 1024})
check("init total_size=1024 -> 200", r.status_code == 200, f"got {r.status_code}")
upload_id = r.json().get("upload_id")
check("upload_id returned", bool(upload_id), "no upload_id")

print("append_chunk enforces free space (507)")
_real_disk_usage = shutil.disk_usage
def _fake_usage(free_bytes):
    return lambda path: types.SimpleNamespace(total=0, used=0, free=free_bytes)

r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "d.bin", "total_size": 1024})
upload_id2 = r.json().get("upload_id")
shutil.disk_usage = _fake_usage(0)
import io
r2 = client.post("/api/files/chunked/upload", headers=ADMIN_HDRS,
                 data={"upload_id": upload_id2, "chunk_index": "0"},
                 files={"data": ("chunk", io.BytesIO(b"x"*10), "application/octet-stream")})
check("append with no free space -> 507", r2.status_code == 507, f"got {r2.status_code}")
exists = (DATA / "temp_chunks" / upload_id2).exists()
check("staging cleaned after 507", not exists, "file still exists")
shutil.disk_usage = _real_disk_usage

print("append_chunk enforces session size limit")
r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "e.bin", "total_size": 50})
upload_id3 = r.json().get("upload_id")
r = client.post("/api/files/chunked/upload", headers=ADMIN_HDRS,
                data={"upload_id": upload_id3, "chunk_index": "0"},
                files={"data": ("chunk", io.BytesIO(b"x"*30), "application/octet-stream")})
check("first chunk within limit -> 200", r.status_code == 200, f"got {r.status_code}")
r = client.post("/api/files/chunked/upload", headers=ADMIN_HDRS,
                data={"upload_id": upload_id3, "chunk_index": "1"},
                files={"data": ("chunk", io.BytesIO(b"x"*30), "application/octet-stream")})
check("second chunk exceeds total_size -> 400", r.status_code == 400, f"got {r.status_code}")
exists = (DATA / "temp_chunks" / upload_id3).exists()
check("staging cleaned after size exceed", not exists, "file still exists")

print("loop append over limit does not grow file")
r = client.post("/api/files/chunked/init", headers=ADMIN_HDRS,
                json={"dest_dir": str(DEST), "filename": "f.bin", "total_size": 100})
upload_id4 = r.json().get("upload_id")
tmp_path4 = DATA / "temp_chunks" / upload_id4
shutil.disk_usage = _fake_usage(0)
for i in range(5):
    r = client.post("/api/files/chunked/upload", headers=ADMIN_HDRS,
                    data={"upload_id": upload_id4, "chunk_index": str(i)},
                    files={"data": ("chunk", io.BytesIO(b"x"*10), "application/octet-stream")})
size = tmp_path4.stat().st_size if tmp_path4.exists() else -1
check("file size unchanged under full disk", size in (0, -1), f"size={size}")
shutil.disk_usage = _real_disk_usage

failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)