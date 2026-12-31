#!/usr/bin/env python3
"""Btrfs maintenance service tests (#655)."""

from __future__ import annotations
import os
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Minimal isolated test
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-btrfs-test")
os.environ.setdefault("ETHOS_JWT_SECRET", "test")

from backend.services import btrfs_maintenance


def test_schedule_persistence():
    # Ensure schedule store works end-to-end
    sched = btrfs_maintenance.get_schedule()
    assert isinstance(sched, dict)
    assert "enabled" in sched
    assert "cron" in sched
    # Update schedule
    new_sched = btrfs_maintenance.set_schedule(True, "0 4 * * 1")
    assert new_sched["enabled"] is True
    assert new_sched["cron"] == "0 4 * * 1"
    # Verify persistence
    sched2 = btrfs_maintenance.get_schedule()
    assert sched2["enabled"] is True
    assert sched2["cron"] == "0 4 * * 1"
    print("schedule persistence PASS")


def test_list_pools_structure():
    # Mock mount discovery and btrfs usage
    fake_mounts = [{"mountpoint": "/mnt/data", "device": "/dev/sda1"}]
    with patch("backend.services.btrfs_maintenance._list_btrfs_mounts", return_value=fake_mounts):
        # Mock subprocess run for btrfs filesystem usage
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = (
            "Device size:        1000000000\nUsed:               500000000\nFree:               500000000\n"
        )
        with patch("backend.services.btrfs_maintenance._run", return_value=mock_proc):
            pools = btrfs_maintenance.list_pools()
            assert isinstance(pools, list)
            assert len(pools) == 1
            p = pools[0]
            assert p["mountpoint"] == "/mnt/data"
            assert p["device"] == "/dev/sda1"
            assert p["usage"]["total"] == 1000000000
            assert p["usage"]["used"] == 500000000
            assert p["usage"]["free"] == 500000000
            print("list_pools structure PASS")


def test_scrub_all_pools_flow():
    # Verify scrub_all_pools updates schedule last_run and handles pools
    fake_mounts = [{"mountpoint": "/mnt/data", "device": "/dev/sda1"}]
    with patch("backend.services.btrfs_maintenance._list_btrfs_mounts", return_value=fake_mounts):
        # Mock start_scrub to avoid real subprocess
        with patch("backend.services.btrfs_maintenance.start_scrub") as mock_start:
            mock_start.return_value = {"pool_id": "mnt_data", "status": "started"}
            # Mock poll_scrub
            with patch("backend.services.btrfs_maintenance.poll_scrub") as mock_poll:
                mock_poll.return_value = {"pool_id": "mnt_data", "status": "idle", "errors": 0}
                summary = btrfs_maintenance.scrub_all_pools()
                assert isinstance(summary, dict)
                assert "mnt_data" in summary
                assert summary["mnt_data"]["status"] == "ok"
                # Verify schedule updated
                sched = btrfs_maintenance.get_schedule()
                assert sched.get("last_run") is not None
                print("scrub_all_pools flow PASS")


def main():
    test_schedule_persistence()
    test_list_pools_structure()
    test_scrub_all_pools_flow()
    # Basic smoke
    pools = btrfs_maintenance.list_pools()
    sched = btrfs_maintenance.get_schedule()
    print(f"Pools found: {len(pools)}")
    print(f"Schedule: {sched}")
    assert isinstance(pools, list)
    assert isinstance(sched, dict)
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
