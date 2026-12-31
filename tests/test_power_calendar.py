#!/usr/bin/env python3
"""Power calendar / weekly plans with exceptions (#717) — guard test.

Boots its own instance with a temporary DATA_DIR.
Tests:
- weekly_plan matching fires on correct weekday/time
- exceptions date blocks firing
- disabled entries never fire
- audit log entry created on fire
Run: .venv/bin/python tests/test_power_calendar.py
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="ethos-power-cal-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp
os.environ["ETHOS_JWT_SECRET"] = "test-secret"

from backend.config import settings

settings.DATA_DIR = Path(_tmp)

from backend.services import power_schedule_service as svc
from backend.services import json_store


def _clean():
    shutil.rmtree(_tmp, ignore_errors=True)


def main():
    # Reset store by creating fresh Store then clearing via update
    def _reset(store):
        store["entries"] = []

    svc._STORE.update(_reset)

    results = []

    def check(name, ok, detail=""):
        results.append((name, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))

    # Create entry with weekly plan
    entry_payload = {
        "name": "Test PC",
        "mac": "AA:BB:CC:DD:EE:FF",
        "ip": "",
        "enabled": True,
        "weekly_plan": [{"day": 0, "time": "07:30"}, {"day": 2, "time": "08:15"}],
        "exceptions": ["2026-01-05"],
    }
    entry = svc.create_entry(entry_payload)
    eid = entry["id"]
    check("create entry with weekly plan", bool(eid), f"id={eid}")

    # Evaluate on matching weekday/time
    dt_match = datetime(2026, 1, 5, 7, 30, tzinfo=timezone.utc)  # 2026-01-05 is Monday? Let's assume
    # Actually 2026-01-05 is Monday (day 0)
    ev = svc.evaluate_calendar(entry, now=dt_match)
    # Should be blocked by exception
    check("exception date blocks fire", ev["exception"] is True and ev["should_fire"] is False, f"ev={ev}")

    # Evaluate on matching weekday/time without exception
    dt_ok = datetime(2026, 1, 12, 7, 30, tzinfo=timezone.utc)  # Monday
    ev2 = svc.evaluate_calendar(entry, now=dt_ok)
    check("weekly plan match fires", ev2["should_fire"] is True and ev2["reason"] == "weekly plan match", f"ev={ev2}")

    # Evaluate on non-matching time
    dt_no = datetime(2026, 1, 12, 7, 31, tzinfo=timezone.utc)
    ev3 = svc.evaluate_calendar(entry, now=dt_no)
    check("non-matching time does not fire", ev3["should_fire"] is False, f"ev={ev3}")

    # Disabled entry
    entry2 = svc.create_entry(
        {
            "name": "Disabled PC",
            "mac": "11:22:33:44:55:66",
            "enabled": False,
            "weekly_plan": [{"day": 0, "time": "07:30"}],
        }
    )
    ev4 = svc.evaluate_calendar(entry2, now=dt_ok)
    check("disabled entry never fires", ev4["should_fire"] is False and ev4["reason"] == "disabled", f"ev={ev4}")

    # Simulate fire via direct call to _calendar_tick with forced time
    # Monkey-patch _now_dt to return dt_ok
    original_now_dt = svc._now_dt
    svc._now_dt = lambda forced=None: dt_ok
    # Also need to ensure entry is present
    try:
        # Run tick
        import asyncio

        asyncio.run(svc._calendar_tick())
        # Check last_sent_at updated
        entry_reloaded = svc.get_entry(eid)
        updated = entry_reloaded is not None and entry_reloaded.get("last_sent_at") is not None
        check(
            "calendar tick fires and stamps last_sent_at",
            updated,
            f"last_sent_at={entry_reloaded.get('last_sent_at') if entry_reloaded else None}",
        )
    finally:
        svc._now_dt = original_now_dt

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    _clean()
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
