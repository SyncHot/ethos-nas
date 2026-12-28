#!/usr/bin/env python3
"""Security app → Account tab smoke (#628).

The Settings → Security section moved into the core Security app as the
"Account" tab (sessions, API keys, 2FA). Boots an isolated EthOS instance,
opens Access Control → Account and checks the three cards render through the
real UI (mountShell loader path), with no page errors.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_security_account_ui.py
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
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-sec-account-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "sec-account-ui-test",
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
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('security')")
            page.wait_for_selector('[data-testid="window-security"]', timeout=15000)

            # The Account tab must exist in the rail and render all three cards.
            page.click('[data-testid="sec-tab-account"]')
            page.wait_for_selector('[data-testid="api-key-card"]', timeout=15000)
            check("API keys card renders", page.locator('[data-testid="api-key-card"]').count() == 1)
            # The cards start as "Loading…" placeholders — wait for the async
            # fills (sequential /api/auth/* round trips) to land before asserting.
            page.wait_for_selector('[data-testid="api-keys-list"]', timeout=20000)
            check(
                "API keys list renders (empty state or rows)",
                page.locator('[data-testid="api-keys-list"]').count() == 1,
            )
            page.wait_for_selector('[data-testid="totp-status-row"]', timeout=20000)
            check("2FA card renders", page.locator('[data-testid="totp-card"]').count() == 1)
            check(
                "2FA status row renders",
                page.locator('[data-testid="totp-status-row"]').count() >= 1,
            )
            wait_for_js(
                page,
                "() => { const el = document.querySelector('[data-testid=\"sessions-card\"]'); return el && !el.innerHTML.includes('Loading…'); }",
                20000,
            )
            check("sessions card renders", page.locator('[data-testid="sessions-card"]').count() == 1)

            # Session info panel (the moved _secKv block) shows the signed-in user.
            kv = page.locator('dl.ui-kv')
            check("session key/value panel renders", kv.count() >= 1)

            # Switching tabs and back re-renders through the loader (no stale view).
            page.click('[data-testid="sec-tab-overview"]')
            page.wait_for_timeout(400)
            page.click('[data-testid="sec-tab-account"]')
            page.wait_for_selector('[data-testid="api-key-card"]', timeout=15000)
            check("Account re-renders after tab switch", page.locator('[data-testid="api-key-card"]').count() == 1)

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