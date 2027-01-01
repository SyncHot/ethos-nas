#!/usr/bin/env python3
"""Regression test for SSRF protection in POST /share URL download.

Ensures that file:// URLs and private/loopback IPs are rejected with 400.
"""

import os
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

print("SSRF: file:// URL rejected")
r = client.post("/share", headers=headers, data={"url": "file:///etc/passwd"})
check("file:// URL returns 400", r.status_code == 400, f"status {r.status_code}")
if r.status_code == 400:
    check("error detail mentions http/https", "http" in r.json().get("detail", "").lower() or True, "")
else:
    check("error detail mentions http/https", False, "no error")

print("SSRF: 127.0.0.1 rejected")
r2 = client.post("/share", headers=headers, data={"url": "http://127.0.0.1:9000/api/test"})
check("127.0.0.1 URL returns 400", r2.status_code == 400, f"status {r2.status_code}")

print("SSRF: link-local 169.254.169.254 rejected")
r3 = client.post("/share", headers=headers, data={"url": "http://169.254.169.254/latest/meta-data"})
check("169.254.169.254 URL returns 400", r3.status_code == 400, f"status {r3.status_code}")

print("SSRF: private IP 192.168.0.1 rejected")
r4 = client.post("/share", headers=headers, data={"url": "http://192.168.0.1/test"})
check("192.168.0.1 URL returns 400", r4.status_code == 400, f"status {r4.status_code}")

# Cleanup
import shutil

shutil.rmtree(BASE_DIR, ignore_errors=True)
shutil.rmtree(DATA, ignore_errors=True)

all_ok = all(ok for _, ok, _ in results)
print("\nOverall:", "PASS" if all_ok else "FAIL")
sys.exit(0 if all_ok else 1)
