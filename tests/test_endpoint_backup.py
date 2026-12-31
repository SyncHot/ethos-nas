#!/usr/bin/env python3
"""Minimal tests for endpoint backup."""

import json
import os
import shutil
import sys
import tempfile
import time

_DATA = tempfile.mkdtemp(prefix="ethos-endpoint-test-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": _DATA,
        "ETHOS_JWT_SECRET": "test-secret",
    }
)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.services import endpoint_backup_store
from backend.services.endpoint_backup_engine import run_endpoint_backup
from backend.services.backup_proc import OperationHandle


async def main():
    # create device
    src = os.path.join(_DATA, "src")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "test.txt"), "w") as f:
        f.write("hello")
    device = endpoint_backup_store.add_device({"name": "test-device", "source_path": src, "status": "idle"})
    print("Device created:", device["id"])
    # create schedule
    dest = os.path.join(_DATA, "dest")
    schedule = endpoint_backup_store.add_schedule(
        {"name": "test-sched", "device_id": device["id"], "destination": dest}
    )
    print("Schedule created:", schedule["id"])
    # run backup
    op = OperationHandle("op1", "endpoint-backup", schedule, "manual")
    result = await run_endpoint_backup(schedule, op)
    print("Backup result:", result)
    # verify generation exists
    gens_dir = os.path.join(dest, "snapshots")
    gens = os.listdir(gens_dir) if os.path.isdir(gens_dir) else []
    print("Generations:", gens)
    ok = len(gens) == 1 and os.path.isfile(os.path.join(dest, "snapshots", gens[0], "data", "test.txt"))
    print("PASS" if ok else "FAIL")
    # verify device status updated
    d = endpoint_backup_store.find_device(device["id"])
    print("Device last_result:", d.get("last_result") if d else None)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
