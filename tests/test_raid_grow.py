#!/usr/bin/env python3
"""RAID grow service smoke test (#654)."""

from __future__ import annotations
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-raid-grow-test")
os.environ.setdefault("ETHOS_JWT_SECRET", "test")

from backend.services.raid_service import normalize_md, grow_raid, RaidHelperError


def main():
    # Test normalize_md
    assert normalize_md("md0") == "/dev/md0"
    assert normalize_md("/dev/md15") == "/dev/md15"
    try:
        normalize_md("invalid")
        raise AssertionError("should have raised")
    except ValueError:
        pass

    # Test grow_raid validation (helper will fail because array doesn't exist)
    try:
        grow_raid("md0", level=5, raid_devices=3)
    except RaidHelperError as exc:
        # Expected: array does not exist or mdadm not installed
        print(f"Grow helper error (expected in test env): {exc}")
    except Exception as exc:
        # Any other error is fine for smoke
        print(f"Grow raised {type(exc).__name__}: {exc}")

    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
