#!/usr/bin/env python3
"""Regression test for share file size limit (issue #1146).

Verifies that uploading a file larger than MAX_SHARE_FILE_SIZE returns 413.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-share-size-test-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "share-size-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.routers.auth import _create_token
from backend.main import app

USER = "marcin"
BASE_DIR = Path("/home") / USER / "Downloads"
BASE_DIR.mkdir(parents=True, exist_ok=True)


def _hdr(token):
    return {"Authorization": "Bearer " + token}


client = TestClient(app)
token = _create_token("1", USER, "user")
headers = _hdr(token)

# Create a temporary file larger than 100 MiB limit
# Use sparse file to avoid allocating full size on disk
tmp_file = tempfile.NamedTemporaryFile(delete=False)
tmp_path = tmp_file.name
tmp_file.close()
# Set size to 101 MiB
size_bytes = 101 * 1024 * 1024
os.truncate(tmp_path, size_bytes)

print(f"Uploading file of size {size_bytes} bytes to /share")
try:
    with open(tmp_path, "rb") as f:
        # TestClient expects file-like object; we stream it
        resp = client.post(
            "/share",
            headers=headers,
            files={"files": ("big.bin", f, "application/octet-stream")},
        )
except Exception as e:
    print(f"Request error: {e}")
    sys.exit(1)
finally:
    os.unlink(tmp_path)

print(f"Response status: {resp.status_code}")
if resp.status_code == 413:
    print("PASS: size limit enforced with 413")
    ok = True
else:
    print(f"FAIL: expected 413, got {resp.status_code}")
    try:
        print("Body:", resp.json())
    except Exception:
        print("Body:", resp.text)
    ok = False

# Cleanup
import shutil

shutil.rmtree(BASE_DIR, ignore_errors=True)
shutil.rmtree(DATA, ignore_errors=True)

sys.exit(0 if ok else 1)
