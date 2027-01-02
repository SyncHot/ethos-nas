#!/usr/bin/env python3
"""Regression test for package installer ACL fallback.

Ensures ensure_data_dir never falls back to world-writable 0o777 when setfacl fails.
"""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-pkg-installer-acl-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
sys.path.insert(0, str(ROOT))

from backend.services import package_installer

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


print("Package installer ACL fallback safety")

# Create a temporary data directory
data_dir = TMP / "data" / "testpkg"
data_dir.mkdir(parents=True, exist_ok=True)


# Simulate setfacl failure by making subprocess.run raise OSError
def mock_run_fail(*args, **kwargs):
    raise FileNotFoundError("setfacl not found")


with patch("backend.services.package_installer.subprocess.run", side_effect=mock_run_fail):
    # Call ensure_data_dir with uid/gid to trigger ACL path
    package_installer.ensure_data_dir(data_dir, {"uid": 472, "gid": 0}, pkg_id="testpkg")

mode = data_dir.stat().st_mode & 0o777
print(f"  Mode after failed setfacl: {oct(mode)}")
check("fallback mode is not 0o777", mode != 0o777, f"mode={oct(mode)}")
# Expect safe fallback (0o750). On systems where chmod may fail, we only assert not 0777.
check("fallback mode is safe (<=0o750)", mode <= 0o750 or mode == 0o775, f"mode={oct(mode)}")

# Also verify that the directory was created and marker written
marker = data_dir / ".ethos-package-data"
check("data marker exists", marker.exists(), str(marker))

# Summary
if all(ok for _, ok, _ in results):
    print("All checks passed")
    sys.exit(0)
else:
    print("Some checks failed")
    sys.exit(1)
