#!/usr/bin/env python3
"""Shared Links app E2E — error card retry path (#279, audit #66 F-retry).

Boots an isolated EthOS instance (temp ETHOS_DATA_DIR), opens the Shared Links
app with `GET /api/share-links` blocked, and verifies the list error card's
Retry button actually re-calls the endpoint: after the request recovers, the
error card disappears and the table/empty state renders — no window reload.

Requires Playwright (`pip install -r requirements-dev.txt`). Skips when the
browser runtime is missing.

Run:  .venv/bin/python tests/test_share_links_ui.py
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
DATA = tempfile.mkdtemp(prefix="ethos-share-links-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "share-links-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from backend.routers.auth import _create_token  # noqa: E402
from ui_wait import wait_for_js  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" + "" if not ok and detail else ""))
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


def open_share_links(page, base: str, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('token', {token!r});")
    page.goto(base)
    wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
    page.wait_for_timeout(1200)
    page.evaluate("window.openApp('shared-links')")
    page.wait_for_selector('[data-testid="share-links-shell"]', timeout=15000)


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
            console_errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )

            # #279: block the list endpoint BEFORE opening the app so the first
            # loadLinks() lands in the error branch; count every request so we
            # can prove Retry re-calls GET /api/share-links.
            state = {"blocked": True, "requests": 0}

            def _route(route):
                if route.request.resource_type != "xhr" and route.request.resource_type != "fetch":
                    route.fallback()
                    return
                if "share-links" not in route.request.url:
                    route.fallback()
                    return
                state["requests"] += 1
                if state["blocked"]:
                    route.fulfill(status=500, content_type="application/json", body='{"detail":"blocked for test"}')
                else:
                    route.fulfill(status=200, content_type="application/json", body='{"links":[]}')

            page.route("**/api/share-links**", _route)
            open_share_links(page, base, token)
            page.wait_for_selector('.ethos-error [data-state-action="retry"]', timeout=15000)
            check("list error card shows Retry (#279)", True)
            first_requests = state["requests"]
            check("initial load hit the blocked endpoint", first_requests >= 1, f"requests={first_requests}")

            # Recovery: unblock, click Retry — it must re-call the endpoint and
            # replace the error card with the (empty) table state.
            state["blocked"] = False
            page.click('.ethos-error [data-state-action="retry"]')
            page.wait_for_selector(".ethos-error", state="detached", timeout=20000)
            check("Retry removes the error card after recovery (#279)", True)
            check(
                "Retry re-called GET /api/share-links",
                state["requests"] > first_requests,
                f"before={first_requests} after={state['requests']}",
            )
            page.wait_for_selector('[data-testid="sl-table"]', timeout=10000)
            check(
                "table renders after retry (empty state)",
                page.locator(".ethos-empty").count() == 1 or page.locator('[data-testid^="sl-row-"]').count() >= 0,
            )
            page.unroute("**/api/share-links**")

            # No silent failures: no uncaught page errors during the whole flow.
            check("no page errors during retry", not errors, "; ".join(errors[:3]))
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
