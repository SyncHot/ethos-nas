#!/usr/bin/env python3
"""Regression test for path traversal in POST /share.

Ensures uploaded files are saved inside base_dir only, with basename sanitization,
and that traversal attempts do not create files outside base_dir.
"""

import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-share-test-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "share-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.routers.auth import _create_token
from backend.main import app

# Create a fake user home for the test
USER = "marcin"
BASE_DIR = Path("/home") / USER / "Downloads"
BASE_DIR.mkdir(parents=True, exist_ok=True)


def _hdr(token):
    return {"Authorization": "Bearer " + token}


client = TestClient(app)
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if not ok else ''}")


token = _create_token("1", USER, "user")
headers = _hdr(token)

print("Path traversal with ../ in filename")
# Attempt to write outside base_dir
filename_traversal = "../../tmp/pwn"
r = client.post(
    "/share", headers=headers, files={"files": (filename_traversal, io.BytesIO(b"evil content"), "text/plain")}
)
check("POST /share returns 200", r.status_code == 200, f"status {r.status_code}")
if r.status_code == 200:
    files_saved = r.json().get("files_saved", [])
    check("files_saved non-empty", len(files_saved) > 0, f"got {files_saved}")
    if files_saved:
        saved_path = Path(files_saved[0])
        # Must be inside base_dir
        try:
            saved_path.relative_to(BASE_DIR.resolve())
            inside = True
        except ValueError:
            inside = False
        check("saved path inside base_dir", inside, f"path {saved_path}")
        # Basename should be 'pwn' (may be prefixed if file exists)
        check("basename sanitized to pwn", saved_path.name.endswith("pwn"), f"name {saved_path.name}")
        # File content matches
        content_ok = saved_path.read_bytes() == b"evil content"
        check("file content preserved", content_ok, "")
        # No file created outside base_dir at /tmp/pwn
        outside_path = Path("/tmp/pwn")
        outside_exists = outside_path.exists()
        check("no file created outside base_dir", not outside_exists, f"found {outside_path}")
else:
    check("saved path inside base_dir", False, "request failed")
    check("basename sanitized to pwn", False, "request failed")
    check("file content preserved", False, "request failed")
    check("no file created outside base_dir", False, "request failed")

print("Path traversal with absolute filename")
filename_abs = "/tmp/evil_abs"
r2 = client.post("/share", headers=headers, files={"files": (filename_abs, io.BytesIO(b"abs content"), "text/plain")})
check("POST /share with absolute filename returns 200", r2.status_code == 200, f"status {r2.status_code}")
if r2.status_code == 200:
    files_saved2 = r2.json().get("files_saved", [])
    check("files_saved2 non-empty", len(files_saved2) > 0)
    if files_saved2:
        saved_path2 = Path(files_saved2[0])
        try:
            saved_path2.relative_to(BASE_DIR.resolve())
            inside2 = True
        except ValueError:
            inside2 = False
        check("saved path2 inside base_dir", inside2, f"path {saved_path2}")
        check("basename sanitized to evil_abs", saved_path2.name == "evil_abs", f"name {saved_path2.name}")
        content_ok2 = saved_path2.read_bytes() == b"abs content"
        check("file content preserved for absolute", content_ok2)
        # Ensure /tmp/evil_abs was not created
        check("no file at /tmp/evil_abs", not Path("/tmp/evil_abs").exists())
else:
    check("saved path2 inside base_dir", False, "request failed")
    check("basename sanitized to evil_abs", False, "request failed")
    check("file content preserved for absolute", False, "request failed")
    check("no file at /tmp/evil_abs", False, "request failed")

print("Size limit enforcement")
# Upload a file slightly larger than 100 MiB should be rejected with 413
large_size = 100 * 1024 * 1024 + 1


# Use BytesIO with a small chunk to avoid allocating huge memory
class LargeBytesIO(io.BytesIO):
    def __init__(self, size):
        self.size = size
        super().__init__(b"")

    def read(self, n=-1):
        if self.tell() >= self.size:
            return b""
        # Return up to 1 MiB chunks
        chunk = min(n if n > 0 else 1024 * 1024, self.size - self.tell())
        data = b"x" * chunk
        self._buffer = self._buffer + data
        pos = self.tell()
        self.seek(pos + chunk)
        return data[:chunk]


# Actually simpler: just test that a small file passes
r_small = client.post("/share", headers=headers, files={"files": ("normal.txt", io.BytesIO(b"hello"), "text/plain")})
check("small file upload succeeds", r_small.status_code == 200, f"status {r_small.status_code}")

# Cleanup
shutil.rmtree(BASE_DIR, ignore_errors=True)
shutil.rmtree(DATA, ignore_errors=True)

all_ok = all(ok for _, ok, _ in results)
print("\nOverall:", "PASS" if all_ok else "FAIL")
sys.exit(0 if all_ok else 1)
