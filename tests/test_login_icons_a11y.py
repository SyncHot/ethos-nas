#!/usr/bin/env python3
"""Login overlay icons & accessibility — regression for #986.

Checks that the login overlay uses uiIcon() SVG glyphs instead of emoji,
and that the password reveal button is keyboard reachable with proper ARIA.

Boots an isolated EthOS instance and drives the real UI with Playwright.
Skips when browser runtime is missing or ETHOS_TEST_BASE is set.
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402

DATA = tempfile.mkdtemp(prefix="ethos-login-icons-a11y-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "login-icons-a11y-test",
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


def main():
    if os.getenv("ETHOS_TEST_BASE"):
        print("SKIP: ETHOS_TEST_BASE set")
        sys.exit(77)

    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        print("SKIP: playwright not available")
        sys.exit(77)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=os.environ,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_ready(base):
            print("FAIL: server did not become ready")
            sys.exit(1)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(base + "/")
            wait_for_js(page, "window.__ethosI18n", timeout=15)

            # Login overlay should be visible (no token)
            overlay = page.locator("#loginOverlay")
            check("login overlay visible", overlay.is_visible())

            # Icons: no emoji in .login-input-icon spans
            icons = page.locator(".login-input-icon")
            count = icons.count()
            check("three login input icons present", count == 3)

            has_emoji = False
            for i in range(count):
                el = icons.nth(i)
                inner = el.inner_html()
                # Emoji characters are unicode, SVG contains <svg>
                if "👤" in inner or "🔑" in inner or "🛡️" in inner:
                    has_emoji = True
                # Check SVG present with width 18
                svg = el.locator("svg")
                if svg.count() == 0:
                    check(f"icon {i} contains SVG", False)
                else:
                    w = svg.get_attribute("width")
                    h = svg.get_attribute("height")
                    check(f"icon {i} size 18x18", w == "18" and h == "18", f"w={w} h={h}")
                    # currentColor
                    stroke = svg.get_attribute("stroke")
                    check(f"icon {i} uses currentColor", stroke == "currentColor")

            check("no emoji in input icons", not has_emoji)

            # Reveal button accessibility
            btn = page.locator("#loginPwToggle")
            check("reveal button exists", btn.count() == 1)
            if btn.count():
                tabindex = btn.get_attribute("tabindex")
                check("reveal button reachable by Tab (no tabindex=-1)", tabindex != "-1")
                aria_label = btn.get_attribute("aria-label")
                check("reveal button has aria-label", aria_label is not None and aria_label != "")
                aria_pressed = btn.get_attribute("aria-pressed")
                check("reveal button has aria-pressed", aria_pressed in ("true", "false"))
                # Check SVG present
                svg_btn = btn.locator("svg")
                check("reveal button contains SVG", svg_btn.count() == 1)
                # Check no emoji text
                btn_text = btn.inner_text()
                check("reveal button has no emoji", "👁" not in btn_text)

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)

    if FAILURES:
        print(f"\nFAILURES: {', '.join(FAILURES)}")
        sys.exit(1)
    print("\nAll checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
