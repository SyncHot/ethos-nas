#!/usr/bin/env python3
"""Tests for NFSv4 pseudo-root and Kerberos sec options (#678).

Covers rendering of v4 exports with fsid/nohide and sec options.
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-nfs-v4-"))
sys.path.insert(0, str(ROOT))

import os
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = "test-secret"
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"

from backend.services import nfs_service

def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def test_v4_rendering():
    exports = [
        {
            "id": "a",
            "path": "/mnt/data",
            "clients": ["192.168.1.0/24(rw,sync)"],
            "enabled": True,
            "sec": "krb5p",
            "v4_enabled": True,
            "v4_fsid": "0",
        }
    ]
    content = nfs_service.render_exports_content(exports, existing="")
    # Expect sec=krb5p merged
    check("sec option merged", "sec=krb5p" in content)
    # Expect fsid and nohide merged
    check("fsid option merged", "fsid=0" in content)
    check("nohide option merged", "nohide" in content)
    # Path preserved
    check("path preserved", "/mnt/data" in content)

def test_sec_default_no_append():
    exports = [
        {
            "id": "a",
            "path": "/mnt/data",
            "clients": ["192.168.1.0/24(rw,sync)"],
            "enabled": True,
        }
    ]
    content = nfs_service.render_exports_content(exports, existing="")
    # With default sec=sys, we should not append sec to keep backward compatibility
    check("default sec not appended", "sec=sys" not in content)
    check("original client preserved", "192.168.1.0/24(rw,sync)" in content)

if __name__ == "__main__":
    test_v4_rendering()
    test_sec_default_no_append()
    print("Done")