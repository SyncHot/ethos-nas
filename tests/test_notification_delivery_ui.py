#!/usr/bin/env python3
"""Notification Center → off-device delivery settings smoke (#622).

The Settings → Alerts section (SMTP / webhook / routed events / recent
deliveries) moved into the Notification Center sheet: the gear button in the
drawer header now fills an admin-only delivery panel. Boots an isolated EthOS
instance and checks through the real UI:

- admin: drawer + gear reveal the delivery panels, SMTP save fires PUT
  /api/notifications/delivery/config, the test button fires POST .../test,
  routed-event checkboxes persist, and the error/retry path recovers;
- viewer: the settings box opens but the delivery panel stays hidden;
- Settings app no longer lists an "Alerts" section.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_notification_delivery_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-notif-delivery-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "notif-delivery-test",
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


def _open_delivery(page) -> None:
    """Open the drawer, then the settings box (gear)."""
    page.click("#notificationDrawerTrigger")
    page.wait_for_selector("#notificationDrawer.open", timeout=10000)
    page.click('[data-testid="notification-settings"]')
    page.wait_for_selector("#notifSettings.open", timeout=10000)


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

            _open_delivery(page)
            # Delivery panel fills for admins.
            wait_for_js(page, "() => { const b = document.getElementById('notifDelivery'); return b && !b.hidden; }", 20000)
            check("delivery panel visible for admin", True)
            page.wait_for_selector('[data-testid="delivery-smtp-panel"]', timeout=15000)
            check("SMTP panel renders", True)
            check("webhook panel renders", page.locator('[data-testid="delivery-webhook-panel"]').count() == 1)
            check("routed-events panel renders", page.locator('[data-testid="delivery-sources-panel"]').count() == 1)
            check("history panel renders", page.locator('[data-testid="delivery-history-panel"]').count() == 1)
            check("save button renders", page.locator('[data-testid="delivery-save"]').count() == 1)

            # SMTP save: fill host/port/from/recipients, enable, PUT config,
            # re-render keeps values. (Backend requires from_addr + ≥1 recipient
            # whenever SMTP is enabled.)
            page.check("#dlSmtpEnabled")
            page.fill("#dlSmtpHost", "smtp.test.local")
            page.fill("#dlSmtpPort", "587")
            page.fill("#dlSmtpFrom", "nas@test.local")
            page.fill("#dlSmtpTo", "me@test.local")
            with page.expect_response(
                lambda r: "/api/notifications/delivery/config" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="delivery-save"]')
            check("SMTP save fires PUT config", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const i = document.getElementById('dlSmtpHost'); return i && i.value === 'smtp.test.local'; }",
                20000,
            )
            check("saved SMTP host persists after re-render", page.input_value("#dlSmtpHost") == "smtp.test.local")

            # Routed events: tick one source, save, it persists.
            page.check('[data-src="health"]')
            with page.expect_response(
                lambda r: "/api/notifications/delivery/config" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="delivery-save"]')
            check("sources save fires PUT config", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-src=\"health\"]'); return b && b.checked; }",
                20000,
            )
            check("routed source persists after re-render", True)

            # Test button: fires PUT config + POST test (result may be ok:false —
            # SMTP is not really configured here; we only assert the flow runs).
            with page.expect_response(
                lambda r: "/api/notifications/delivery/test" in r.url and r.request.method == "POST", timeout=20000
            ) as resp_info:
                page.click('[data-testid="delivery-test-smtp"]')
            check("test email fires POST test", resp_info.value.status < 500, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.getElementById('dlTestSmtp'); return b && !b.disabled; }",
                20000,
            )
            check("test button re-enables after run", True)

            # Error/retry: block the config endpoint, toggle settings closed/open,
            # expect the error card, then recover via Retry.
            blocked = {"on": True}

            def _route(route):
                if blocked["on"]:
                    route.fulfill(status=500, content_type="application/json", body='{"detail":"blocked for test"}')
                else:
                    route.fallback()

            page.route("**/api/notifications/delivery/config", _route)
            # NOTE: a failed test leaves a persistent error toast at top-right
            # (error toasts never auto-dismiss) which overlaps the drawer gear —
            # pre-existing layout quirk, flagged for polish in the [QA] ticket.
            # JS click bypasses the hit-test until then.
            page.eval_on_selector('[data-testid="notification-settings"]', 'el => el.click()')   # close
            # state=attached: a closed settings box is display:none, so "visible"
            # would never match.
            page.wait_for_selector("#notifSettings:not(.open)", state="attached", timeout=10000)
            page.eval_on_selector('[data-testid="notification-settings"]', 'el => el.click()')   # reopen → refetch fails
            page.wait_for_selector('[data-testid="notif-delivery-retry"]', timeout=20000)
            check("delivery error card shows Retry", True)
            blocked["on"] = False
            page.eval_on_selector('[data-testid="notif-delivery-retry"]', 'el => el.click()')
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"delivery-smtp-panel\"]')", 20000)
            check("Retry re-renders the delivery panel", True)
            page.unroute("**/api/notifications/delivery/config")

            # Settings app no longer has an Alerts section.
            page.evaluate("window.openApp('settings')")
            page.wait_for_selector('[data-testid="window-settings"]', timeout=15000)
            rail_text = page.locator('[data-testid="settings-rail"]').inner_text()
            check("Settings rail has no Alerts section", "Alerts" not in rail_text, rail_text[:200])

            check("admin: no page errors", not errors, "; ".join(errors[:5]))
            context.close()

            # ── viewer flow: settings box opens, delivery panel stays hidden ──
            user_context = browser.new_context(viewport={"width": 1280, "height": 900})
            user_context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            user_page = user_context.new_page()
            user_errors: list[str] = []
            user_page.on("pageerror", lambda exc: user_errors.append(str(exc)))

            user_page.goto(base)
            wait_for_js(user_page, "typeof window.openApp === 'function'", timeout=20000)
            _open_delivery(user_page)
            wait_for_js(
                user_page,
                "() => { const b = document.getElementById('notifDelivery'); return b && (b.hidden || b.innerHTML === ''); }",
                15000,
            )
            check("viewer: delivery panel stays hidden", user_page.locator('[data-testid="delivery-smtp-panel"]').count() == 0)
            check("viewer: device toggles still visible", user_page.locator("#notifSoundToggle").count() == 1)
            check("viewer: no page errors", not user_errors, "; ".join(user_errors[:5]))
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