#!/usr/bin/env python3
"""Sharing app E2E — error card retry path (#275).

Boots an isolated EthOS instance (temp ETHOS_DATA_DIR), opens the Sharing app,
blocks `GET /api/sharing/outgoing`, and verifies the section error card offers
a working Retry action: after the request recovers, clicking Retry re-renders
the section with data — no section switch required.

Requires Playwright (`pip install -r requirements-dev.txt`). Skips when the
browser runtime is missing.

Run:  .venv/bin/python tests/test_sharing_ui.py
"""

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
DATA = tempfile.mkdtemp(prefix="ethos-sharing-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "sharing-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from backend.routers.auth import _create_token  # noqa: E402
from ui_wait import wait_for_js  # noqa: E402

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


def open_sharing(page, base: str, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('token', {token!r});")
    page.goto(base)
    wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
    page.wait_for_timeout(1200)
    page.evaluate("window.openApp('sharing')")
    page.wait_for_selector('[data-testid="sharing-shell"]', timeout=15000)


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
            except Exception as exc:  # browser binary missing
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1400, "height": 900})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            open_sharing(page, base, token)

            check("Sharing window renders the shell", page.locator('[data-testid="sharing-shell"]').count() == 1)

            # Happy path first: the default section loads.
            page.wait_for_selector('[data-testid="sharing-incoming-panel"]', timeout=15000)
            check("incoming section renders", page.locator('[data-testid="sharing-incoming-panel"]').count() == 1)

            # #275: block the outgoing endpoint, switch to "Shared by me" — the
            # error card must offer Retry, and Retry must re-render after recovery.
            blocked = {"on": True}

            def _route(route):
                if blocked["on"]:
                    route.fulfill(status=500, content_type="application/json", body='{"detail":"blocked for test"}')
                else:
                    route.fallback()

            page.route("**/api/sharing/outgoing", _route)
            page.click('[data-testid="sharing-nav-outgoing"]')
            page.wait_for_selector('.ethos-error [data-state-action="retry"]', timeout=15000)
            check("outgoing error card shows Retry (#275)", True)
            check(
                "error card replaces the section view",
                page.locator('[data-testid="sharing-outgoing-panel"]').count() == 0,
            )

            blocked["on"] = False
            page.click('.ethos-error [data-state-action="retry"]')
            page.wait_for_selector('[data-testid="sharing-outgoing-panel"]', timeout=20000)
            check("Retry re-renders the outgoing section after recovery (#275)", True)
            page.unroute("**/api/sharing/outgoing")

            # The incoming section still recovers normally afterwards.
            page.click('[data-testid="sharing-nav-incoming"]')
            page.wait_for_selector('[data-testid="sharing-incoming-panel"]', timeout=15000)
            check("incoming section still renders after the error path", True)

            # #276: the Access button must give immediate feedback (modal opens at
            # once with a skeleton), a double click must not stack a second modal,
            # and a fetchEffective failure must surface as error state + notify.
            fake_out = {
                "grants": [
                    {
                        "id": "g-test",
                        "kind": "path",
                        "resource": "/srv/test",
                        "label": "test folder",
                        "all": True,
                        "recipients": [],
                        "updated_at": "2026-12-21T10:00:00Z",
                    }
                ]
            }
            page.route(
                "**/api/sharing/outgoing",
                lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(fake_out)),
            )
            page.click('[data-testid="sharing-nav-outgoing"]')
            page.wait_for_selector('[data-testid="sharing-access-g-test"]', timeout=15000)

            # Keep the effective endpoint pending: the modal must show a skeleton right away.
            page.route("**/api/sharing/grants/g-test/effective", lambda route: None)
            page.click('[data-testid="sharing-access-g-test"]')
            page.wait_for_selector('[data-testid="ethos-modal"] .ethos-skeleton', timeout=5000)
            check("Access opens the modal immediately with a skeleton (#276)", True)

            # Double click (synthetic clicks bypass overlay hit-testing) must not stack modals.
            page.evaluate(
                "() => { const b = document.querySelector('[data-testid=sharing-access-g-test]');"
                " if (b) { b.click(); b.click(); } }"
            )
            page.wait_for_timeout(400)
            check(
                "double click does not stack a second modal (#276)",
                page.locator('[data-testid="ethos-modal"]').count() == 1,
            )

            page.click('[data-testid="ethos-modal-close"]')
            page.unroute("**/api/sharing/grants/g-test/effective")

            # Error path: reload for fresh module state, then make effective fail with a 500.
            open_sharing(page, base, token)
            page.route(
                "**/api/sharing/outgoing",
                lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(fake_out)),
            )
            page.route(
                "**/api/sharing/grants/g-test/effective",
                lambda route: route.fulfill(
                    status=500, content_type="application/json", body='{"detail":"effective blocked for test"}'
                ),
            )
            page.click('[data-testid="sharing-nav-outgoing"]')
            page.wait_for_selector('[data-testid="sharing-access-g-test"]', timeout=15000)
            page.click('[data-testid="sharing-access-g-test"]')
            page.wait_for_selector('[data-testid="ethos-modal-body"] .ethos-error', timeout=10000)
            check("fetch error renders an error state inside the modal (#276)", True)
            check(
                "fetch error also raises a notification (#276)",
                page.locator('[data-testid^="notification-"]').count() >= 1,
            )
            page.unroute("**/api/sharing/outgoing")
            page.unroute("**/api/sharing/grants/g-test/effective")

            check("no page errors", not errors, "; ".join(errors[:3]))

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
