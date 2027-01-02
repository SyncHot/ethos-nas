#!/usr/bin/env python3
"""Regression test for Files toolbar accessibility (issue #978).

Ensures every icon-only toolbar button has an accessible name via aria-label
and toggle buttons expose state via aria-pressed. Uses Playwright to verify
the rendered DOM, not source text.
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
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402

DATA = tempfile.mkdtemp(prefix="ethos-files-a11y-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "files-a11y-test",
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


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base):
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
            print((proc.stderr.read()[-2000:] if proc.stderr else ""))
            return 1

        try:
            from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
        except ImportError:
            print("playwright not installed — skipping")
            return 0

        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            page.goto(base)
            page.wait_for_load_state("domcontentloaded", timeout=15000)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            # Open Files app
            page.evaluate("window.openApp('files')")
            page.wait_for_selector('[data-testid="window-files"]', timeout=15000)

            # Give the toolbar a moment to render
            page.wait_for_selector(".fm-toolbar", timeout=10000)

            # Buttons that must have a non-empty aria-label
            checks = [
                ('[data-action="fm-toggle-sidebar"]', "aria-label", True),
                ('[data-testid="fm-upload-btn"]', "aria-label", True),
                ('[data-testid="fm-upload-folder-btn"]', "aria-label", True),
                ('[data-testid="fm-new-folder-btn"]', "aria-label", True),
                ('[data-testid="fm-copy-btn"]', "aria-label", True),
                ('[data-testid="fm-cut-btn"]', "aria-label", True),
                ('[data-testid="fm-paste-btn"]', "aria-label", True),
                ('[data-testid="fm-zip-btn"]', "aria-label", True),
                ('[data-testid="fm-refresh-btn"]', "aria-label", True),
                ('[data-testid="fm-density-btn"]', "aria-label", True),
                ('[data-testid="fm-sort-btn"]', "aria-label", True),
                ('[data-testid="fm-star-btn"]', "aria-label", True),
            ]

            for sel, attr, required in checks:
                el = page.locator(sel).first
                if el.count() == 0:
                    check(f"find {sel}", False, "not found")
                    continue
                val = el.get_attribute(attr)
                ok = bool(val and val.strip())
                check(f"{sel} has non-empty {attr}", ok, f"value={val!r}")

            # Toggle hidden files: aria-label and aria-pressed
            sel = '[data-testid="fm-toggle-hidden"]'
            el = page.locator(sel).first
            if el.count():
                label = el.get_attribute("aria-label")
                pressed = el.get_attribute("aria-pressed")
                check(f"{sel} aria-label present", bool(label and label.strip()), f"label={label!r}")
                check(f"{sel} aria-pressed present", bool(pressed in ("true", "false")), f"pressed={pressed!r}")
            else:
                check(f"find {sel}", False, "not found")

            # View mode segmented buttons
            for mode in ["grid", "list"]:
                sel = f'[data-testid="fm-view-{mode}"]'
                el = page.locator(sel).first
                if el.count() == 0:
                    check(f"find {sel}", False, "not found")
                    continue
                label = el.get_attribute("aria-label")
                pressed = el.get_attribute("aria-pressed")
                check(f"{sel} aria-label", bool(label and label.strip()), f"label={label!r}")
                check(f"{sel} aria-pressed", bool(pressed in ("true", "false")), f"pressed={pressed!r}")

            browser.close()

        print(f"\n{len([c for c in FAILURES])} failures")
        return 1 if FAILURES else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
