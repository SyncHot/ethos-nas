#!/usr/bin/env python3
"""Accessibility regression for sortable table headers (#980).

Verifies that sortableTh renders a focusable <button> inside the <th>,
aria-sort stays on the <th>, no inline style is used, and Enter flips sort.

Run: .venv/bin/python tests/test_sortable_headers_a11y.py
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402

DATA = tempfile.mkdtemp(prefix="ethos-sort-a11y-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "sort-a11y-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)

from backend.routers.auth import _create_token

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base):
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def main():
    if os.environ.get("ETHOS_TEST_BASE"):
        print("Skipping self-spawned UI test on ETHOS_TEST_BASE")
        sys.exit(77)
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
            err = proc.stderr.read() if proc.stderr else ""
            print(err[-2000:])
            return 1
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("Skipping: playwright not installed")
            return 77
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as e:
                print(f"Skipping: chromium unavailable ({e})")
                return 77
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            ctx.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = ctx.new_page()
            page.goto(base, wait_until="networkidle")
            # wait for app shell
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('processes')")
            # table appears after data load; wait for first header
            page.wait_for_selector("th[data-sort]", timeout=15000)

            # Check aria-sort on th
            th = page.locator('th[data-sort="mem"]')
            aria = th.get_attribute("aria-sort")
            check(
                "th has aria-sort",
                aria is not None and aria in ("none", "ascending", "descending"),
                f"aria-sort={aria}",
            )

            # Check no inline style cursor:pointer on th
            style = th.get_attribute("style") or ""
            check("th has no inline cursor style", "cursor:pointer" not in style, f"style={style}")

            # Check button inside th
            btn = page.locator('th[data-sort="mem"] button.ui-sort-btn')
            exists = btn.count() > 0
            check("header contains ui-sort-btn", exists)
            if exists:
                btn_text = btn.inner_text()
                check("button contains label", "RAM" in btn_text or "mem" in btn_text.lower(), f"text={btn_text}")

            # Check button is focusable and Enter flips sort
            if exists:
                btn.first.focus()
                before = th.get_attribute("aria-sort")
                page.keyboard.press("Enter")
                time.sleep(0.6)
                after = th.get_attribute("aria-sort")
                check(
                    "Enter on button flips aria-sort",
                    before != after or (before == "none" and after in ("ascending", "descending")),
                    f"before={before} after={after}",
                )

            # Verify CSS does not use inline style
            # Also check services table
            page.evaluate("window.openApp('services')")
            page.wait_for_selector("th[data-sort]", timeout=15000)
            th2 = page.locator('th[data-sort="name"]')
            btn2 = page.locator('th[data-sort="name"] button.ui-sort-btn')
            check("services header contains ui-sort-btn", btn2.count() > 0)
            aria2 = th2.get_attribute("aria-sort")
            check("services th has aria-sort", aria2 is not None)

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if FAILURES:
        print(f"\nRESULT: FAIL ({len(FAILURES)} checks)")
        return 1
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
