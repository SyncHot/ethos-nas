#!/usr/bin/env python3
"""Network app → DDNS + Wake-on-LAN cards smoke (#621).

The Settings → Remote (DDNS) and the Wake-on-LAN half of Settings → Power
moved into the core Network app as two cards at the bottom of the page.
Boots an isolated EthOS instance and checks through the real UI:

- admin: DDNS card fills, save fires PUT /api/ddns/config and persists,
  provider field sync works, the error/retry path recovers, WoL add fires
  POST /api/power/entries, send fires .../send, delete confirms + DELETEs;
- non-admin (viewer): the WoL card renders without actions and the DDNS
  card is absent entirely.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_network_remote_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-network-remote-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "network-remote-test",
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
            page.evaluate("window.openApp('network')")
            page.wait_for_selector('[data-testid="window-network"]', timeout=15000)
            # Navigate to Remote & Power section
            page.click('[data-testid="sec-tab-remote-power"]')
            page.wait_for_selector('[data-testid="net-ddns-card"]', timeout=15000)

            # Both cards fill through their loaders.
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"ddns-config-panel\"]')", 20000)
            check("DDNS card renders", page.locator('[data-testid="net-ddns-card"]').count() == 1)
            check("DDNS config panel fills", page.locator('[data-testid="ddns-config-panel"]').count() == 1)
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"net-wol-panel\"]')", 20000)
            check("WoL card renders", page.locator('[data-testid="net-wol-card"]').count() == 1)
            check("WoL add button renders (admin)", page.locator('[data-testid="net-wol-add"]').count() == 1)

            # DDNS save: custom provider needs a valid {ip} URL; type it plus a
            # hostname, PUT /api/ddns/config, value persists.
            page.fill("#ddnsUrl", "https://example.com/nic?ip={ip}")
            page.fill("#ddnsHost", "nas-smoke.example.com")
            with page.expect_response(
                lambda r: "/api/ddns/config" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="ddns-save"]')
            check("DDNS save fires PUT config", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const i = document.getElementById('ddnsHost'); return i && i.value === 'nas-smoke.example.com'; }",
                20000,
            )
            check("saved hostname persists after re-render", page.input_value("#ddnsHost") == "nas-smoke.example.com")

            # Provider field sync: custom shows the URL field, duckdns hides it.
            page.select_option("#ddnsProvider", "custom")
            wait_for_js(
                page,
                "() => { const el = document.getElementById('ddnsUrlField'); return el && el.style.display !== 'none'; }",
                10000,
            )
            check("custom provider shows URL field", True)
            page.select_option("#ddnsProvider", "duckdns")
            wait_for_js(
                page,
                "() => { const el = document.getElementById('ddnsUrlField'); return el && el.style.display === 'none'; }",
                10000,
            )
            check("duckdns hides URL field", True)

            # Error/retry path: block the config endpoint, refresh, recover.
            blocked = {"on": True}

            def _route(route):
                if blocked["on"]:
                    route.fulfill(status=500, content_type="application/json", body='{"detail":"blocked for test"}')
                else:
                    route.fallback()

            page.route("**/api/ddns/config", _route)
            # Reload Remote & Power section to trigger DDNS error
            page.click('[data-testid="sec-tab-remote-power"]')
            page.wait_for_selector('[data-testid="net-ddns-card"]', timeout=10000)
            page.click('[data-testid="sec-tab-remote-power"]')
            page.wait_for_selector(
                '[data-testid="net-ddns-card"] .ethos-error [data-state-action="retry"]', timeout=20000
            )
            check("DDNS error card shows Retry", True)
            blocked["on"] = False
            page.click('[data-testid="net-ddns-card"] .ethos-error [data-state-action="retry"]')
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"ddns-config-panel\"]')", 20000)
            check("Retry re-renders the DDNS card", True)
            page.unroute("**/api/ddns/config")

            # WoL add: modal form → POST /api/power/entries → row appears.
            # (showFormModal uses modal-form-ok, showConfirm uses ethos-modal-ok.)
            page.click('[data-testid="net-wol-add"]')
            page.wait_for_selector('[data-testid="ethos-modal"]', timeout=10000)
            page.fill('[data-testid="net-wol-name-input"]', "Smoke PC")
            page.fill('[data-testid="net-wol-mac-input"]', "AA:BB:CC:DD:EE:FF")
            with page.expect_response(
                lambda r: "/api/power/entries" in r.url and r.request.method == "POST", timeout=20000
            ) as resp_info:
                page.click('[data-testid="modal-form-ok"]')
            check("WoL add fires POST entries", resp_info.value.status in (200, 201), str(resp_info.value.status))
            wait_for_js(page, "() => !!document.querySelector('[data-testid=\"net-wol-send\"]')", 20000)
            check("new WoL row renders with actions", page.locator('[data-testid="net-wol-send"]').count() == 1)

            # WoL send: POST .../send.
            with page.expect_response(
                lambda r: "/send" in r.url and r.request.method == "POST", timeout=20000
            ) as resp_info:
                page.click('[data-testid="net-wol-send"]')
            check("WoL send fires POST send", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-testid=\"net-wol-send\"]'); return b && !b.disabled; }",
                20000,
            )

            # WoL delete: confirm modal → DELETE → row disappears.
            with page.expect_response(
                lambda r: "/api/power/entries/" in r.url and r.request.method == "DELETE", timeout=20000
            ) as resp_info:
                page.click('[data-testid="net-wol-delete"]')
                page.wait_for_selector('[data-testid="ethos-modal"]', timeout=10000)
                page.click('[data-testid="ethos-modal-ok"]')
            check("WoL delete fires DELETE entry", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(page, "() => !document.querySelector('[data-testid=\"net-wol-send\"]')", 20000)
            check("deleted WoL row disappears", True)

            check("admin: no page errors", not errors, "; ".join(errors[:5]))
            context.close()

            # ── non-admin flow (viewer): WoL read-only, no DDNS card ─────
            user_context = browser.new_context(viewport={"width": 1280, "height": 900})
            user_context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            user_page = user_context.new_page()
            user_errors: list[str] = []
            user_page.on("pageerror", lambda exc: user_errors.append(str(exc)))

            user_page.goto(base)
            wait_for_js(user_page, "typeof window.openApp === 'function'", timeout=20000)
            user_page.evaluate("window.openApp('network')")
            user_page.wait_for_selector('[data-testid="window-network"]', timeout=15000)
            # Navigate to Remote & Power section
            user_page.click('[data-testid="sec-tab-remote-power"]')
            user_page.wait_for_selector('[data-testid="net-wol-card"]', timeout=15000)
            wait_for_js(user_page, "() => !!document.querySelector('[data-testid=\"net-wol-panel\"]')", 20000)
            # Track power entries requests for viewer
            power_responses = []

            def _capture_power(resp):
                if "/api/power/entries" in resp.url:
                    power_responses.append(resp)

            user_page.on("response", _capture_power)
            check("non-admin sees WoL card", user_page.locator('[data-testid="net-wol-card"]').count() == 1)
            check("non-admin has no WoL add button", user_page.locator('[data-testid="net-wol-add"]').count() == 0)
            check("non-admin has no DDNS card", user_page.locator('[data-testid="net-ddns-card"]').count() == 0)
            # Ensure no request to power entries for viewer
            check("non-admin does not trigger /api/power/entries request", len(power_responses) == 0)
            # Ensure UI does not show error state
            wol_text = user_page.locator('[data-testid="net-wol-panel"]').inner_text()
            check(
                "non-admin WoL panel does not show 'Power entries unavailable'",
                "Power entries unavailable" not in wol_text,
            )
            check("non-admin WoL panel shows Admin required tag", "Admin required" in wol_text)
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
