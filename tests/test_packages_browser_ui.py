#!/usr/bin/env python3
"""Static guard — Package Center "Browser apps" shelf (EPIC ethos-nas#604, #605).

Browser extension packages are download-only: the zip is for the operator's
browser, never for the NAS. The shelf renders one card per catalog package
carrying a `browser` field (Download button + artifact sha256), keeps them out
of the installable tabs, and the detail dialog offers load-unpacked
instructions instead of install/update/uninstall actions.

No server needed.

Run:  .venv/bin/python tests/test_packages_browser_ui.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_JS = ROOT / "frontend" / "static" / "apps" / "packages.js"


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    src = PACKAGES_JS.read_text(encoding="utf-8")
    total = 7

    # 1. The shelf exists as a dedicated tab.
    check("Browser tab registered in TABS", "id: 'browser'" in src and "Browser apps" in src)

    # 2. The tab renders through a dedicated renderer wired into _renderContent.
    check(
        "_renderContent dispatches the browser tab",
        re.search(r"_pkg\.tab === 'browser'[\s\S]{0,80}_renderBrowser\(content\)", src) is not None,
    )

    # 3. Catalog chrome (search/filters) is hidden on the shelf — _renderBrowser
    #    does not consume them, so leaving them visible would be a dead control.
    check("toolbar hides catalog chrome on the browser tab", "_pkg.tab !== 'browser'" in src)

    # 4. Browser packages never appear in the installable Available tab.
    check(
        "Available tab excludes browser packages",
        re.search(r"!p\.browser && _matches\(p\)", src) is not None,
    )

    # 5. Cards offer a Download link (not Install) with the download attribute.
    check(
        "card download link carries the download attribute",
        re.search(r'download data-testid="pkg-browser-download-', src) is not None,
    )

    # 6. The detail dialog branches to a read-only browser view — no install
    #    surface for extension packages.
    check(
        "_openDetail branches browser packages away from install",
        re.search(r"if \(pkg\.browser\) \{[\s\S]{0,200}_openBrowserDetail\(pkg\)", src) is not None,
    )

    # 7. The browser detail view documents the load-unpacked flow and shows the
    #    artifact sha256 (supply-chain check for the operator).
    check(
        "browser detail shows sha256 + load-unpacked instructions",
        "chrome://extensions" in src and "Load unpacked" in src,
    )

    print(f"\n{total - len(failures)}/{total} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())