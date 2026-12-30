#!/usr/bin/env python3
"""Test one-touch USB backup feature."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import backup_store, backup_jobs

def main():
    # create temp source
    src = tempfile.mkdtemp(prefix="usb-backup-src-")
    dst = tempfile.mkdtemp(prefix="usb-backup-dst-")
    os.makedirs(os.path.join(src, "data"), exist_ok=True)
    Path(os.path.join(src, "data", "file.txt")).write_text("hello")
    # create schedule
    sched = {
        "id": backup_store.new_id(),
        "name": "USB test",
        "source": src,
        "destination": dst,
        "type": "folder",
        "enabled": False,
        "cron": "0 2 * * *",
        "options": {},
        "retention": {"keep_last":1,"keep_daily":0,"keep_weekly":0,"keep_monthly":0},
        "verify_after_run": True,
        "skip_if_missing": False,
    }
    err = backup_store.validate_schedule(sched)
    if err:
        print(f"FAIL validation: {err}")
        sys.exit(1)
    op = backup_jobs.submit(sched, "backup", "manual")
    print(f"PASS schedule created op {op.op_id}")
    # check status
    status = backup_jobs.status()
    if status["running"] or len(status["queue"])>0:
        print("PASS job queued/running")
    else:
        print("FAIL job not queued")
        sys.exit(1)
    # cleanup
    import shutil
    shutil.rmtree(src)
    shutil.rmtree(dst)
    print("PASS USB backup test")

if __name__ == "__main__":
    main()