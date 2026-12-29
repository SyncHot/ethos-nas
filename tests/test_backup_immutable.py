#!/usr/bin/env python3
"""Guard tests for immutable / append-only ransomware guard."""

import os
import sys
import tempfile

_DATA = tempfile.mkdtemp(prefix="ethos-backup-immutable-")
os.environ.update({
    "ETHOS_DATA_DIR": _DATA,
    "ETHOS_JWT_SECRET": "immutable-test",
    "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
})
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.services import backup_store

FAILURES = []

def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)

def main():
    print("\n[immutable option normalization]")
    opts = backup_store.norm_options({"protect": True}, "folder")
    check("protect normalized to True", opts.get("protect") is True, str(opts))
    opts2 = backup_store.norm_options({}, "folder")
    check("protect defaults to False", opts2.get("protect") is False, str(opts2))
    opts3 = backup_store.norm_options({"protect": "yes"}, "folder")
    check("protect coerced from truthy", opts3.get("protect") is True, str(opts3))

    print("\n[immutable schedule handling]")
    src = tempfile.mkdtemp(prefix="bm-src-")
    dst = tempfile.mkdtemp(prefix="bm-dst-")
    sched = backup_store.normalize_schedule({
        "name": "TestProtect",
        "type": "folder",
        "source": src,
        "destination": dst,
        "options": {"protect": True},
    })
    check("schedule keeps protect flag", sched["options"].get("protect") is True, str(sched["options"]))

    print(f"\n{len(FAILURES)} failure(s)")
    return 0 if not FAILURES else 1

if __name__ == "__main__":
    sys.exit(main())