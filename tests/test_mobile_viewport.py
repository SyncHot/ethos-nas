#!/usr/bin/env python3
"""Static guard — mobile viewport hygiene for the desktop shell and Books PWA (#463).

Rules (follow-up of audit #438, findings F-1/F-4):

1. `frontend/index.html` ships the same meta viewport as the five standalone
   PWAs: `viewport-fit=cover`, so notched devices render edge-to-edge and the
   chrome reserves `env(safe-area-inset-*)` itself.
2. The shell topbar grows by `--safe-top` (defined from
   `env(safe-area-inset-top, 0px)`) instead of sitting under the cutout.
3. Mobile full-screen `.app-window` and the Books app use `100dvh` with a
   `100vh` fallback pair — on iOS Safari `100vh` includes the area behind the
   interactive toolbar, which makes bottom inputs unreachable.

No server needed.

Run:  .venv/bin/python tests/test_mobile_viewport.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

INDEX_HTML = ROOT / "frontend" / "index.html"
DESKTOP_CSS = ROOT / "frontend" / "static" / "css" / "desktop.css"
BOOKS_CSS = ROOT / "frontend" / "static" / "css" / "books.css"

PWA_PAGES = ["notes.html", "videos.html", "music.html", "books.html", "terminal.html"]

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
        failures.append(name)


def main() -> int:
    index = INDEX_HTML.read_text(encoding="utf-8")

    # 1. Shell meta viewport matches the PWAs.
    m = re.search(r'<meta name="viewport" content="([^"]*)"', index)
    check("index.html has a viewport meta", m is not None)
    shell_vp = m.group(1) if m else ""
    check(
        "index.html viewport has viewport-fit=cover (#463)",
        "viewport-fit=cover" in shell_vp,
        f"content={shell_vp!r}",
    )
    for page in PWA_PAGES:
        text = (ROOT / "frontend" / page).read_text(encoding="utf-8")
        check(
            f"{page} keeps viewport-fit=cover",
            "viewport-fit=cover" in text,
        )

    desktop = DESKTOP_CSS.read_text(encoding="utf-8")

    # 2. Safe-area token + topbar reservation.
    check(
        "desktop.css defines --safe-top from env(safe-area-inset-top)",
        re.search(r"--safe-top:\s*env\(safe-area-inset-top", desktop) is not None,
    )
    topbar = re.search(r"\.topbar \{(.*?)\}", desktop, re.S)
    check("desktop.css has a .topbar rule", topbar is not None)
    if topbar:
        body = topbar.group(1)
        check(
            ".topbar height includes --safe-top (#463)",
            "calc(var(--topbar-h) + var(--safe-top))" in body,
        )
        check(
            ".topbar pads by --safe-top (#463)",
            re.search(r"padding:\s*var\(--safe-top\)", body) is not None,
        )

    # 3. dvh with vh fallback — mobile full-screen window.
    mobile_win = re.search(r"\.app-window \{[^}]*position: fixed[^}]*\}", desktop, re.S)
    check("desktop.css has the mobile .app-window rule", mobile_win is not None)
    if mobile_win:
        rule = mobile_win.group(0)
        check(
            "mobile .app-window uses 100dvh (#463)",
            "100dvh" in rule,
        )
        check(
            "mobile .app-window keeps the 100vh fallback (#463)",
            "100vh" in rule,
        )
    check(
        "body uses 100dvh after the 100vh fallback (#463)",
        re.search(r"height:\s*100vh;\s*height:\s*100dvh;", desktop) is not None,
    )

    books = BOOKS_CSS.read_text(encoding="utf-8")
    check(
        "books.css .bk-login pairs 100vh with 100dvh (#463)",
        re.search(r"min-height:\s*100vh;\s*min-height:\s*100dvh;", books) is not None,
    )
    check(
        "books.css .bk-app pairs 100vh with 100dvh (#463)",
        re.search(r"\.bk-app \{[^}]*min-height:\s*100vh;[^}]*min-height:\s*100dvh;", books) is not None,
    )

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nall mobile-viewport checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
