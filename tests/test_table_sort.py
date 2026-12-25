#!/usr/bin/env python3
"""Static guard — shared sortable table headers (#481).

The rule: clickable column sorting lives in one helper
(`frontend/static/core/table-sort.js`) — `sortableTh()` markup with a
`data-sort` key + `aria-sort` state, `nextSort()` toggle logic and a generic
client-side comparator. Apps must not re-implement header sorting inline.

Currently wired: processes.js (server + client columns) and services.js
(Service/Status columns). No server needed.

Run:  .venv/bin/python tests/test_table_sort.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "frontend" / "static"
HELPER = STATIC / "core" / "table-sort.js"
PROCESSES = STATIC / "apps" / "processes.js"
SERVICES = STATIC / "apps" / "services.js"

FAILURES: list[str] = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)
    return bool(ok)


def main() -> int:
    helper = HELPER.read_text(encoding="utf-8")

    check("helper exists", HELPER.is_file())
    for fn in ("sortableTh", "nextSort", "sortItems"):
        check(f"helper exports {fn}", re.search(rf"export function {fn}\(", helper) is not None)
    check("sortableTh emits aria-sort", "aria-sort=" in helper and "ascending" in helper and "descending" in helper)
    check("sortableTh emits data-sort", "data-sort=" in helper)

    for app, path in (("processes.js", PROCESSES), ("services.js", SERVICES)):
        src = path.read_text(encoding="utf-8")
        check(f"{app} imports table-sort.js", "../core/table-sort.js" in src)
        check(f"{app} uses sortableTh", "sortableTh(" in src)
        # No hand-rolled header markup with an inline arrow anymore.
        check(f"{app} has no inline data-sort <th>", 'style="cursor:pointer;">' not in src)

    services = SERVICES.read_text(encoding="utf-8")
    check(
        "services sorts by name + status headers", "sortableTh('name'" in services and "sortableTh('status'" in services
    )
    check("services keeps default order when no header clicked", "_sortItems(items)" in services)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("OK — shared table-sort helper wired into processes + services.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
