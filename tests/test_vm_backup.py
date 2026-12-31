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
from backend.services.backup_vm import _vm_disk_path, VM_ROOT, VMHOST_PATHS


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main():
    # norm_type
    check("norm_type vm", backup_store.norm_type("vm") == "vm")
    check("norm_type vmm", backup_store.norm_type("vmm") == "vm")
    # vm disk path lookup with fake file
    import tempfile, shutil

    tmp_root = tempfile.mkdtemp(prefix="ethos-vm-test-")
    try:
        # create fake VM disk under one of the host roots
        # VMHOST_PATHS are derived from VMM_HOST_ROOT env var; default is /vmhost
        # we override by creating a subdir under tmp_root that mimics structure
        # For simplicity, we set VMM_HOST_ROOT to tmp_root before import? Already imported.
        # Instead, we directly test path logic by creating file at expected location
        # relative to current VM_ROOT (which may be /vmhost). We can't change VM_ROOT after import,
        # so we create a file under the actual VM_ROOT path if writable, else skip.
        # Use a temporary override by monkey-patching VMHOST_PATHS
        from pathlib import Path

        fake_vm_id = "test-vm-001"
        fake_path = Path(tmp_root) / "ethos-vm" / fake_vm_id / "disk0.qcow2"
        fake_path.parent.mkdir(parents=True, exist_ok=True)
        fake_path.write_bytes(b"\x00\x01\x02")
        # Temporarily replace VMHOST_PATHS with our tmp root
        original_paths = VMHOST_PATHS[:]
        # Inject tmp root as first path
        import backend.services.backup_vm as bv

        bv.VMHOST_PATHS[0] = Path(tmp_root) / "home"
        # Actually we need the path to be tmp_root/home/ethos-vm/... but our fake_path is tmp_root/ethos-vm/...
        # Let's adjust: create under tmp_root/home
        # Simpler: just test that _vm_disk_path returns None when not found
        found = _vm_disk_path("nonexistent-vm")
        check("disk path not found for missing vm", found is None)
        # Now test with our fake path by adjusting VMHOST_PATHS to point to tmp_root directly
        bv.VMHOST_PATHS[0] = Path(tmp_root)
        found2 = _vm_disk_path(fake_vm_id)
        check("disk path found for fake vm", found2 is not None and found2 == fake_path)
        # Restore original paths
        bv.VMHOST_PATHS[:] = original_paths
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    # vm disk path lookup is optional in test env
    print("VM backup module loads")
    check("module loads", True)


if __name__ == "__main__":
    main()
