#!/usr/bin/env python3
"""RAID scrub tests — cyclic check, mismatch alerting, per-array results.

Run: .venv/bin/python tests/test_raid_scrub.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-raid-scrub-data-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
sys.path.insert(0, str(ROOT))

from backend.services import raid_service

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main():
    try:
        print("raid_service — scrub store initialization")
        results = raid_service.get_scrub_results()
        check("empty store on first read", results == {}, str(results))

        print("raid_service — start_scrub mocked")
        # Mock helper
        captured = {}

        def fake_run(cmd, input=None, capture_output=None, text=None, timeout=None):
            captured["cmd"] = cmd
            captured["input"] = input

            class Proc:
                returncode = 0
                stdout = json.dumps({"ok": True, "md": "/dev/md0", "mismatch_count": 0})
                stderr = ""

            return Proc()

        real_run = raid_service.subprocess.run
        raid_service.subprocess.run = fake_run
        try:
            res = raid_service.start_scrub("md0")
            check("start_scrub returns helper result", res.get("ok") is True)
            # Store updated
            store = raid_service.get_scrub_results()
            entry = store.get("md0")
            check("store updated with running status", entry and entry.get("status") == "running", str(entry))
        finally:
            raid_service.subprocess.run = real_run

        print("raid_service — poll_scrub with mismatches")

        def fake_run_mismatch(cmd, input=None, capture_output=None, text=None, timeout=None):
            class Proc:
                returncode = 0
                stdout = json.dumps({"mismatch_count": 128, "sync_action": "idle"})
                stderr = ""

            return Proc()

        raid_service.subprocess.run = fake_run_mismatch
        emitted = []
        import backend.services.notifications_service as ns

        real_emit = ns.emit_event
        ns.emit_event = lambda kind, title, message="", **kw: emitted.append(
            {"kind": kind, "title": title, "message": message, **kw}
        )
        try:
            status = raid_service.poll_scrub("md0")
            check("poll returns mismatch", status["mismatch_count"] == 128, str(status))
            store = raid_service.get_scrub_results()
            entry = store.get("md0")
            check("store records mismatch", entry is not None and entry.get("mismatch_count") == 128, str(entry))
            check("store status idle after finish", entry is not None and entry.get("status") == "idle", str(entry))
            check(
                "notification emitted for mismatches",
                len(emitted) == 1 and emitted[0]["kind"] == "warning",
                str(emitted),
            )
            check("dedupe_key set", emitted[0].get("dedupe_key") == "raid-scrub-mismatch:md0", str(emitted[0]))
        finally:
            raid_service.subprocess.run = real_run
            ns.emit_event = real_emit

        print("raid_service — scrub_all_arrays")
        # Mock get_raid_status
        real_get_status = raid_service.get_raid_status
        raid_service.get_raid_status = lambda: {"arrays": [{"name": "md0"}, {"name": "md1"}]}
        # Mock start_scrub
        calls = []
        real_start = raid_service.start_scrub
        raid_service.start_scrub = lambda md: calls.append(md) or {"ok": True}
        try:
            summary = raid_service.scrub_all_arrays()
            check("scrub_all started both arrays", set(summary.keys()) == {"md0", "md1"}, str(summary))
            check("start_scrub called for both", set(calls) == {"md0", "md1"}, str(calls))
        finally:
            raid_service.get_raid_status = real_get_status
            raid_service.start_scrub = real_start

    except Exception as exc:
        import traceback

        traceback.print_exc()
        check(f"unexpected exception: {exc}", False)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} RAID scrub check(s) failed")
        return 1
    print("All RAID scrub checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
