#!/usr/bin/env python3
"""Btrfs maintenance service smoke test (#655)."""
from __future__ import annotations
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Minimal isolated test
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-btrfs-test")
os.environ.setdefault("ETHOS_JWT_SECRET", "test")

from backend.services.btrfs_maintenance import list_pools, get_schedule

def main():
    pools = list_pools()
    print(f"Pools found: {len(pools)}")
    for p in pools:
        print(f"  {p['mountpoint']} -> {p['device']} usage {p['usage']}")
    sched = get_schedule()
    print(f"Schedule: {sched}")
    # Basic assertions
    assert isinstance(pools, list)
    assert isinstance(sched, dict)
    print("PASS")
    return 0

if __name__ == "__main__":
    sys.exit(main())