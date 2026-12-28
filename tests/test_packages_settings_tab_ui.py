#!/usr/bin/env python3
"""Packages app → Settings tab smoke (#620).

The Settings → Packages section (default data folder for Docker-backed
packages) moved into the core Packages app as the "Settings" tab. Boots an
isolated EthOS instance and checks through the real UI:

- admin: tab renders, the folder input fills from GET /api/packages/settings,
  Save fires PUT with the typed path and the value persists after re-render,
  Reset to default fires PUT "" and clears the input;
- non-admin (viewer): the tab renders but Save/Reset stay disabled.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_packages_settings_tab_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-pkg-settings-tab-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "pkg-settings-tab-test",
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
    user_token = _create_token("viewer", "viewer", "user")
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

            # ── admin flow ──────────────────────────────────────────────
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('packages')")
            page.wait_for_selector('[data-testid="window-packages"]', timeout=15000)
            page.click('[data-testid="pkg-tab-settings"]')

            # The tab fetches /api/packages/settings — wait for the input.
            wait_for_js(page, "() => !!document.querySelector('#pkg-data-root')", 20000)
            check("settings tab renders", page.locator('[data-testid="pkg-data-root"]').count() == 1)
            check("save button renders", page.locator('[data-testid="pkg-data-save"]').count() == 1)
            check("reset button renders", page.locator('[data-testid="pkg-data-reset"]').count() == 1)
            check(
                "catalog search hidden on settings tab",
                page.eval_on_selector("#pkgSearchWrap", "el => el.hidden") is True,
            )

            # Save: type a path, PUT /api/packages/settings, value persists.
            page.fill("#pkg-data-root", "/mnt/ethos-test-data-root")
            with page.expect_response(
                lambda r: "/api/packages/settings" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="pkg-data-save"]')
            check("save fires PUT settings", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const i = document.querySelector('#pkg-data-root'); return i && i.value === '/mnt/ethos-test-data-root'; }",
                20000,
            )
            check("saved folder persists after re-render", page.input_value("#pkg-data-root") == "/mnt/ethos-test-data-root")

            # Reset: PUT "" clears back to the built-in location.
            with page.expect_response(
                lambda r: "/api/packages/settings" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="pkg-data-reset"]')
            check("reset fires PUT settings", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const i = document.querySelector('#pkg-data-root'); return i && i.value === ''; }",
                20000,
            )
            check("reset clears the input", page.input_value("#pkg-data-root") == "")

            check("admin: no page errors", not errors, "; ".join(errors[:5]))
            context.close()

            # ── non-admin flow (viewer): actions stay locked ────────────
            user_context = browser.new_context(viewport={"width": 1280, "height": 900})
            user_context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            user_page = user_context.new_page()
            user_errors: list[str] = []
            user_page.on("pageerror", lambda exc: user_errors.append(str(exc)))

            user_page.goto(base)
            wait_for_js(user_page, "typeof window.openApp === 'function'", timeout=20000)
            user_page.evaluate("window.openApp('packages')")
            user_page.wait_for_selector('[data-testid="window-packages"]', timeout=15000)
            user_page.click('[data-testid="pkg-tab-settings"]')
            wait_for_js(user_page, "() => !!document.querySelector('[data-testid=\"pkg-data-save\"]')", 20000)
            check(
                "non-admin save disabled",
                user_page.eval_on_selector('[data-testid="pkg-data-save"]', "el => el.disabled") is True,
            )
            check(
                "non-admin reset disabled",
                user_page.eval_on_selector('[data-testid="pkg-data-reset"]', "el => el.disabled") is True,
            )
            check("non-admin: no page errors", not user_errors, "; ".join(user_errors[:5]))
            user_context.close()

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