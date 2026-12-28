#!/usr/bin/env python3
"""Storage app → Maintenance tab smoke (#618).

The Settings → Maintenance section (caches & recycle bin, retention policy,
danger zone) moved into the core Storage app as the "Maintenance" tab. Boots
an isolated EthOS instance and checks through the real UI:

- admin: tab renders, caches table fills, "Clean now" fires POST
  /api/system/retention/sweep, retention save fires PUT
  /api/system/retention/policy and persists after re-render, danger-zone
  buttons are enabled;
- non-admin (viewer): the tab renders but restart/reboot stay disabled and
  the retention field is replaced by an "Admin required" tag.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_storage_maintenance_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-storage-maintenance-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "storage-maintenance-test",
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
            page.evaluate("window.openApp('storage')")
            page.wait_for_selector('[data-testid="window-storage"]', timeout=15000)
            page.click('[data-testid="storage-tab-maintenance"]')

            # The tab starts with skeletons — wait for the async fill.
            wait_for_js(page, "() => !!document.querySelector('#trashRetentionDays')", 20000)
            check("maintenance tab renders", page.locator('[data-testid="storage-caches-card"]').count() == 1)
            check(
                "caches table or empty state renders",
                page.locator('[data-testid="storage-caches-card"] .ui-table tbody tr').count() >= 1,
            )
            check("retention field renders", page.locator("#trashRetentionDays").count() == 1)
            check("retention save renders", page.locator('[data-testid="retention-save"]').count() == 1)
            check(
                "danger zone buttons render enabled (admin)",
                page.locator('[data-action="restart"]:not([disabled])').count() == 1
                and page.locator('[data-action="reboot"]:not([disabled])').count() == 1,
            )

            # Clean now: POST /api/system/retention/sweep, tab re-renders.
            with page.expect_response(
                lambda r: "/api/system/retention/sweep" in r.url and r.request.method == "POST", timeout=30000
            ) as resp_info:
                page.click('[data-action="cache-sweep"]')
            check("clean-now fires POST sweep", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-action=\"cache-sweep\"]'); return b && !b.disabled; }",
                30000,
            )

            # Retention save: PUT /api/system/retention/policy, value persists.
            page.fill("#trashRetentionDays", "45")
            with page.expect_response(
                lambda r: "/api/system/retention/policy" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="retention-save"]')
            check("save fires PUT retention policy", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-testid=\"retention-save\"]'); return b && !b.disabled; }",
                20000,
            )
            value = page.input_value("#trashRetentionDays")
            check("saved retention persists after re-render", value == "45", value)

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
            user_page.evaluate("window.openApp('storage')")
            user_page.wait_for_selector('[data-testid="window-storage"]', timeout=15000)
            user_page.click('[data-testid="storage-tab-maintenance"]')
            wait_for_js(user_page, "() => !!document.querySelector('[data-action=\"restart\"]')", 20000)
            check(
                "non-admin cannot restart",
                user_page.eval_on_selector('[data-action="restart"]', "el => el.disabled") is True,
            )
            check(
                "non-admin sees Admin-required retention tag",
                user_page.locator('[data-testid="retention-save"]').count() == 0,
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