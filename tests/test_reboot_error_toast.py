#!/usr/bin/env python3
"""Reboot-server error feedback guard (issue #423, audit #410).

Static guard — no server needed:

    .venv/bin/python tests/test_reboot_error_toast.py

The topbar "Reboot Server" handler must never fail silently: a network error,
a non-JSON body or an HTTP failure all have to surface a toast, matching the
"Restart App" handler. Guards the things that regress silently (an empty
`catch (_) {}`, an unguarded `await res.json()` on an error response).
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WM = ROOT / "frontend" / "static" / "core" / "window-manager.js"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main() -> int:
    src = WM.read_text()

    # The safe reader must come from core/api.js.
    check(
        "window-manager imports readErrorDetail",
        re.search(r"import\s*{[^}]*readErrorDetail[^}]*}\s*from\s*'\./api\.js'", src) is not None,
    )

    # Isolate the reboot handler: from its selector to the next topbar handler.
    start = src.find("topbar-reboot-server")
    end = src.find("topbar-change-password", start)
    check("reboot handler found", start != -1 and end > start)
    section = src[start:end] if start != -1 and end > start else ""

    # No silent failure paths (#423).
    check("no empty catch in reboot handler", not re.search(r"catch\s*(\(\w*\))?\s*\{\s*\}", section))
    check("no unguarded res.json() in reboot handler", "await res.json()" not in section)

    # Positive feedback on every failure branch.
    check(
        "error branch toasts via readErrorDetail",
        "readErrorDetail(res" in section and "showUnifiedToast" in section,
    )
    check(
        "network-failure catch toasts like Restart App",
        "Could not reach the server" in section,
    )

    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
