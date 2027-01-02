#!/usr/bin/env python3
"""Overview reset dashboard — modal confirm, no native confirm, no reload.

Regression for #984: reset button must use showConfirm with danger tone,
call resetLayout, and re-render in place without location.reload().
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

DATA = tempfile.mkdtemp(prefix="ethos-overview-reset-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "overview-reset-test",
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
    if os.environ.get("ETHOS_TEST_BASE"):
        print("[SKIP] self-spawn UI test — run without ETHOS_TEST_BASE")
        return 77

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
            return 77

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 77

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

            wait_for_js(page, "() => !!document.querySelector('[data-action=\"reset-dashboard\"]')", 20000)
            check("reset button renders", page.locator('[data-action="reset-dashboard"]').count() == 1)

            # Click reset — should open modal, not native confirm
            page.click('[data-action="reset-dashboard"]')
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"ethos-modal\"]')", 10000)
            check("modal appears after reset click", page.locator('[data-testid="ethos-modal"]').count() == 1)
            check("no native confirm dialog", not dialog_seen, "native confirm was triggered")

            title = page.locator('[data-testid="ethos-modal-title"]').inner_text()
            check("modal title mentions reset", "Reset dashboard" in title, title)

            ok_btn = page.locator('[data-testid="ethos-modal-ok"]')
            btn_class = ok_btn.get_attribute("class") or ""
            check("confirm button uses danger tone", "ethos-modal-btn-danger" in btn_class, btn_class)

            # Cancel should leave layout untouched and not reload
            url_before = page.url
            page.click('[data-testid="ethos-modal-cancel"]')
            wait_for_js(page, "() => !document.querySelector('[data-testid=\"ethos-modal\"]')", 5000)
            check("modal closes on cancel", page.locator('[data-testid="ethos-modal"]').count() == 0)
            check("page not reloaded after cancel", page.url == url_before, f"{url_before} -> {page.url}")

            # Re-open and confirm
            page.click('[data-action="reset-dashboard"]')
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"ethos-modal\"]')", 10000)
            page.click('[data-testid="ethos-modal-ok"]')
            wait_for_js(page, "() => !document.querySelector('[data-testid=\"ethos-modal\"]')", 5000)
            check("modal closes after confirm", page.locator('[data-testid="ethos-modal"]').count() == 0)

            # Verify no reload
            check("page not reloaded after confirm", page.url == url_before, f"{url_before} -> {page.url}")

            # Verify widgets still rendered (re-render in place)
            wait_for_js(page, "() => !!document.querySelector('.ui-grid')", 5000)
            grid = page.locator(".ui-grid")
            check("widget grid still present", grid.count() == 1)
            # At least one widget card should exist
            cards = page.locator(".ui-grid .ui-panel")
            check("widgets re-rendered after reset", cards.count() >= 1, f"cards={cards.count()}")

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
