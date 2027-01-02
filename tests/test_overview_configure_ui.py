#!/usr/bin/env python3
"""Overview configure dashboard button — no native alert, modal instead.

Regression for #983: clicking Configure dashboard must not open window.alert,
must open the shared modal with widget list.
"""

from __future__ import annotations

import json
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

DATA = tempfile.mkdtemp(prefix="ethos-overview-configure-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "overview-configure-test",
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

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            dialog_seen = False

            def on_dialog(d):
                nonlocal dialog_seen
                dialog_seen = True
                d.dismiss()

            page.on("dialog", on_dialog)
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('overview')")
            page.wait_for_selector('[data-testid="window-overview"]', timeout=15000)

            # Wait for configure button to be present
            wait_for_js(page, "() => !!document.querySelector('[data-action=\"configure-dashboard\"]')", 20000)
            check("configure button renders", page.locator('[data-action="configure-dashboard"]').count() == 1)

            # Click configure — should open modal, not native alert
            page.click('[data-action="configure-dashboard"]')
            # Give modal time to appear
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"ethos-modal\"]')", 10000)
            check("modal appears after click", page.locator('[data-testid="ethos-modal"]').count() == 1)
            check("no native alert dialog", not dialog_seen, "native alert was triggered")
            title = page.locator('[data-testid="ethos-modal-title"]').inner_text()
            check("modal title is Dashboard configuration", "Dashboard configuration" in title, title)
            body = page.locator('[data-testid="ethos-modal-body"]').inner_text()
            check("modal body lists widgets", "CPU" in body and "Available widgets" in body, body[:200])

            # Close modal
            page.click('[data-testid="ethos-modal-close"]')
            wait_for_js(page, "() => !document.querySelector('[data-testid=\"ethos-modal\"]')", 5000)
            check("modal closes", page.locator('[data-testid="ethos-modal"]').count() == 0)

            check("no page errors", not errors, "; ".join(errors[:5]))

            browser.close()

        return 1 if FAILURES else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
