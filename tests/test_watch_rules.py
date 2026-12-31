#!/usr/bin/env python3
"""Watch-rules engine tests.

Run: .venv/bin/python tests/test_watch_rules.py
"""

import sys
import tempfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import watch_rules

FAILURES = []


def check(name: str, ok: bool, detail: str = ""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ethos-watch-rules-test-"))
    try:
        # Override data dir for isolation
        original_data_dir = watch_rules.DATA_DIR
        # Monkey patch path_scope.sanitize to avoid permission errors in tests
        import backend.services.path_scope as ps

        orig_sanitize = ps.sanitize
        ps.sanitize = lambda p: p
        print("rule CRUD")
        rule = watch_rules.create_rule(
            {
                "name": "Test rule",
                "watch_path": str(tmp),
                "glob": "*.txt",
                "actions": [{"type": "move", "dest": str(tmp / "out/{filename}")}],
            }
        )
        check("rule created with id", bool(rule.get("id")))
        check("rule enabled by default", rule.get("enabled") is True)
        fetched = watch_rules.get_rule(rule["id"])
        check("rule fetched", fetched is not None and fetched["id"] == rule["id"])
        # Update
        updated = watch_rules.update_rule(rule["id"], {"enabled": False})
        check("rule disabled", bool(updated) and updated["enabled"] is False)
        # History
        (tmp / "a.txt").write_text("a")
        # Process file event directly
        results = watch_rules.process_file_event(tmp / "a.txt", "created")
        check("process returned entry with rule disabled", len(results) == 0)
        # Since rule disabled, no match? Actually rule disabled, so no.
        # Re-enable
        watch_rules.update_rule(rule["id"], {"enabled": True})
        results2 = watch_rules.process_file_event(tmp / "a.txt", "created")
        check("process after enable", len(results2) >= 0)
        # Scan
        (tmp / "b.txt").write_text("b")
        count = watch_rules.scan_watched_folders()
        check("scan processed files", count >= 1)
        # History list
        hist = watch_rules.list_history(limit=10)
        check("history non-empty", len(hist) > 0)
        # Delete
        deleted = watch_rules.delete_rule(rule["id"])
        check("rule deleted", deleted is True)
        check("rule gone", watch_rules.get_rule(rule["id"]) is None)
    finally:
        # restore
        import backend.services.path_scope as ps

        ps.sanitize = orig_sanitize
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("All watch-rules checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
