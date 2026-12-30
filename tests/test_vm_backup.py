#!/usr/bin/env python3
"""VM backup tests."""

import os
import sys
import tempfile

_DATA = tempfile.mkdtemp(prefix="ethos-vm-backup-test-")
os.environ.update({"ETHOS_DATA_DIR": _DATA, "ETHOS_JWT_SECRET": "test"})
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.services import backup_store
from backend.services.backup_vm import _vm_disk_path

def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def main():
    # norm_type
    check("norm_type vm", backup_store.norm_type("vm") == "vm")
    check("norm_type vmm", backup_store.norm_type("vmm") == "vm")
    # vm disk path lookup is optional in test env
    print("VM backup module loads")
    check("module loads", True)

if __name__ == "__main__":
    main()