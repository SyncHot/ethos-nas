#!/usr/bin/env python3
"""SMART self-test scheduling — service-level tests.

Pure service test (no server): writes into a throw-away ETHOS_DATA_DIR.
"""

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-smart-sched-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
sys.path.insert(0, str(ROOT))

from backend.services import health_monitor_service as hms  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def _write_store(payload):
    (DATA_DIR / "smart_history.json").write_text(json.dumps(payload), encoding="utf-8")


def main():
    try:
        print("smart schedule — interval constant")
        check(
            "interval constant exists", hasattr(hms, "_SMART_TEST_INTERVAL_DAYS") and hms._SMART_TEST_INTERVAL_DAYS == 7
        )

        print("smart schedule — store last_test")
        now = datetime.now(timezone.utc)
        _write_store(
            {
                "version": 2,
                "devices": {
                    "/dev/sda": {
                        "last_seen": now.isoformat(timespec="seconds"),
                        "attrs": {},
                        "prev_attrs": None,
                        "samples": [],
                        "last_test": (now - timedelta(days=8)).isoformat(timespec="seconds"),
                    }
                },
            }
        )
        hist = hms._load_smart_history()
        dev_rec = hist["devices"].get("/dev/sda")
        check("last_test persisted", dev_rec is not None and dev_rec.get("last_test") is not None)

        print("smart schedule — parse iso")
        if dev_rec is None:
            raise AssertionError("dev_rec is None")
        iso = hms._parse_iso(dev_rec["last_test"])
        check("parse iso works", iso is not None)

        print("smart schedule — helpers exist")
        check("_run_smart_self_test callable", callable(getattr(hms, "_run_smart_self_test", None)))
        check("_parse_self_test_log callable", callable(getattr(hms, "_parse_self_test_log", None)))

    finally:
        shutil.rmtree(DATA_DIR, ignore_errors=True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("All SMART schedule checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
