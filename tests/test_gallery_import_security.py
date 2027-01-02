#!/usr/bin/env python3
"""Security regression tests for gallery import:
- Zip-slip protection
- source_path scope enforcement
"""

import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from backend.services import gallery_import, path_scope


def test_zip_slip_rejected():
    # Create a zip with a path traversal entry
    tmpdir = tempfile.mkdtemp(prefix="ethos-test-zipslip-")
    try:
        zip_path = Path(tmpdir) / "evil.zip"
        # Create a file to include
        payload = Path(tmpdir) / "payload.txt"
        payload.write_text("hello")
        # Build zip with ../ entry
        with zipfile.ZipFile(zip_path, "w") as z:
            z.write(payload, arcname="../../evil.txt")
        target = Path(tmpdir) / "target"
        target.mkdir()
        # Use admin scope so source_path passes sanitization
        with path_scope.system_scope(username="marcin", role="admin"):
            try:
                gallery_import.import_takeout(str(zip_path), str(target), "marcin")
                print("FAIL zip_slip_rejected: no error raised")
                return False
            except ValueError as e:
                if "Unsafe zip entry" in str(e) or "Zip slip" in str(e):
                    print("PASS zip_slip_rejected")
                    return True
                else:
                    print(f"FAIL zip_slip_rejected: wrong error {e}")
                    return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_source_path_outside_scope():
    # Create a file outside allowed roots
    tmpdir = tempfile.mkdtemp(prefix="ethos-test-scope-")
    try:
        zip_path = Path(tmpdir) / "dummy.zip"
        with zipfile.ZipFile(zip_path, "w") as z:
            z.writestr("a.txt", "data")
        # Use non-admin user scope to test source_path sanitization
        try:
            with path_scope.system_scope(username="testuser", role="user"):
                # Directly test sanitize raises 403 for path outside scope
                path_scope.sanitize(str(zip_path))
                print("FAIL source_path_outside_scope: no error raised")
                return False
        except Exception as e:
            from fastapi import HTTPException

            if isinstance(e, HTTPException) and e.status_code == 403:
                print("PASS source_path_outside_scope")
                return True
            else:
                msg = str(e)
                if "Access denied" in msg or "outside" in msg.lower():
                    print("PASS source_path_outside_scope (via ValueError)")
                    return True
                print(f"FAIL source_path_outside_scope: {type(e).__name__} {e}")
                return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    ok1 = test_zip_slip_rejected()
    ok2 = test_source_path_outside_scope()
    if ok1 and ok2:
        print("All security checks passed")
        sys.exit(0)
    else:
        print("Security checks failed")
        sys.exit(1)
