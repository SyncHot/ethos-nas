#!/usr/bin/env python3
"""Static guard — Package Center "Phone apps" PWA shelf (#324).

The pattern (docs/pwa-apps-inventory.md § Decyzja, issue #324): core PWAs are
phone channels, not signed catalog packages. Package Center renders them on a
dedicated shelf with one discovery card per app: open link, copy link,
add-to-homescreen instructions and a per-browser "installed" pin. The card
must use the shared shell classes only (docs/app-ui.md) — no style injection,
no hardcoded colours — and must not navigate via `window.open` on data
attributes (open-redirect surface).

No server needed.

Run:  .venv/bin/python tests/test_packages_pwa_ui.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_JS = ROOT / "frontend" / "static" / "apps" / "packages.js"

HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{3,8}\b")
RAW_COLOUR = re.compile(r"color\s*:\s*(?:#|white\b|black\b)", re.IGNORECASE)
INLINE_STYLE = re.compile(r"<style[\s>]|createElement\(['\"]style['\"]\)")
# Issue references in comments (#324) look like hex colours to a naive scan.
LINE_COMMENT = re.compile(r"^\s*//.*$", re.M)


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    src = PACKAGES_JS.read_text(encoding="utf-8")

    # 1. The shelf exists as a dedicated tab.
    check("PWA tab registered in TABS", "id: 'pwa'" in src and "Phone apps" in src)

    # 2. /videos is on the shelf (the pattern ticket's card).
    check(
        "PWA_APPS carries the /videos entry",
        re.search(r"id:\s*'videos'[\s\S]{0,200}path:\s*'/videos'", src) is not None,
    )

    # 2b. /terminal is on the shelf (#327 — same pattern, appended entry).
    check(
        "PWA_APPS carries the /terminal entry",
        re.search(r"id:\s*'terminal'[\s\S]{0,400}path:\s*'/terminal'", src) is not None,
    )

    # 2c. /notes is on the shelf (#326 — phone channel of the sticky-notes
    # package; same pattern, appended entry).
    check(
        "PWA_APPS carries the /notes entry",
        re.search(r"id:\s*'notes'[\s\S]{0,400}path:\s*'/notes'", src) is not None,
    )

    # 2d. /books is on the shelf (#325 — phone channel of the ethos-books
    # package; same pattern, appended entry).
    check(
        "PWA_APPS carries the /books entry",
        re.search(r"id:\s*'books'[\s\S]{0,400}path:\s*'/books'", src) is not None,
    )

    # 2e. /music is on the shelf (#323 — phone channel of the ethos-music
    # package; same pattern, appended entry).
    check(
        "PWA_APPS carries the /music entry",
        re.search(r"id:\s*'music'[\s\S]{0,400}path:\s*'/music'", src) is not None,
    )

    # 3. The tab renders through a dedicated renderer wired into _renderContent.
    check("_renderPwa defined", "function _renderPwa(" in src)
    check(
        "_renderContent dispatches the pwa tab",
        re.search(r"_pkg\.tab === 'pwa'[\s\S]{0,80}_renderPwa\(content\)", src) is not None,
    )

    # 4. Card affordances: open link (anchor, never window.open), copy link,
    #    per-browser pin via localStorage, and install instructions.
    check("open control is an anchor with rel=noopener", 'target="_blank" rel="noopener"' in src)
    check("no window.open navigation on data attributes", "window.open(" not in src)
    check("copy-link button present", "data-pwa-copy" in src and "clipboard.writeText" in src)
    check("installed pin persisted per browser", "ethos-pwa-pinned" in src and "localStorage" in src)
    check("add-to-homescreen instructions present", "Add to Home Screen" in src)

    # 5. Shared shell classes only (docs/app-ui.md): no style injection and no
    #    hardcoded colours introduced by the shelf.
    code = LINE_COMMENT.sub("", src)
    check("no <style> injection", INLINE_STYLE.search(code) is None)
    check("no hardcoded colours", HEX_COLOUR.search(code) is None and RAW_COLOUR.search(code) is None)
    check("card uses shared ui-*/pkg-card classes", "ui-panel ui-card pkg-card" in src)

    # 6. The shelf hides the catalog-only search/filter chrome.
    check(
        "toolbar hides catalog chrome on the pwa tab",
        re.search(r"_pkg\.tab !== 'sources' && _pkg\.tab !== 'pwa'", src) is not None,
    )

    print()
    if failures:
        print(f"FAIL — {len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("PASS — Package Center PWA shelf guard OK (#324)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
