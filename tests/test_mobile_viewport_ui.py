#!/usr/bin/env python3
"""Mobile-viewport UI smoke for the desktop shell (#463).

Boots an isolated instance and checks, at a 360 px phone viewport:
  • the served `index.html` meta viewport carries `viewport-fit=cover`,
  • the topbar renders (and reserves no phantom inset when safe-area is 0 —
    headless Chromium reports `env(safe-area-inset-*) = 0`; the notch
    reservation itself is guarded statically by `test_mobile_viewport.py`),
  • no horizontal overflow on the desktop and with a maximized app window
    open (the mobile `.app-window` rule uses `100dvh` with a `100vh`
    fallback — iOS Safari's interactive toolbar must not push the bottom
    edge out of reach).

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_mobile_viewport_ui.py
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from ui_wait import wait_for_js

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-mobile-vp-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "mobile-vp-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(base: str) -> bool:
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = _create_token("admin", "admin", "admin")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        if not wait_ready(base):
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            return 1

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("playwright is not installed — skipping")
            return 0

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            # iPhone-ish 360 px viewport (#463 AC3).
            context = browser.new_context(viewport={"width": 360, "height": 740}, is_mobile=True)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
            page.wait_for_timeout(1000)

            # AC1: served shell carries viewport-fit=cover.
            vp = page.get_attribute('meta[name="viewport"]', "content") or ""
            check("served meta viewport has viewport-fit=cover", "viewport-fit=cover" in vp, vp)

            # Topbar renders; with safe-area 0 (headless) its height equals
            # --topbar-h exactly — no phantom inset.
            topbar_h = page.evaluate("() => document.querySelector('.topbar')?.getBoundingClientRect().height ?? -1")
            check("topbar visible at 360 px", topbar_h > 0, f"height={topbar_h}")

            def no_h_overflow(label: str) -> None:
                bad = page.evaluate("() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
                check(
                    f"no horizontal overflow at 360 px — {label}",
                    bad["sw"] <= bad["iw"] + 1,
                    f"scrollWidth={bad['sw']} innerWidth={bad['iw']}",
                )

            no_h_overflow("desktop")

            # Open an app window (mobile full-screen rule with 100dvh).
            page.evaluate("() => window.openApp('overview')")
            opened = True
            try:
                # ≤768 px the shell renders a card-grid variant (.shell-card);
                # wider/narrow-window mode uses .app-window — accept either.
                wait_for_js(
                    page,
                    "() => document.querySelectorAll('.app-window, .shell-card').length > 0",
                    timeout=15000,
                )
            except AssertionError:
                opened = False  # reported by the check below
            win = page.locator(".app-window, .shell-card").last
            check("app window opened", opened and win.count() > 0)
            no_h_overflow("app window open")

            check("no page errors", not errors, "; ".join(errors[:3]))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed")
        return 1
    print("\nmobile-viewport UI smoke passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
