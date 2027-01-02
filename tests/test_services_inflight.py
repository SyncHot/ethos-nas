"""Playwright regression test — Services in-flight state guard.

Verifies that clicking a service action disables the row's buttons and shows
a working status while the request is in flight, preventing duplicate actions.
"""

import os
import sys
import time

from playwright.sync_api import sync_playwright
from ui_wait import wait_for_js
from wait_utils import wait_api

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
PASS = os.environ.get("ETHOS_TEST_PASSWORD", "")
if not PASS:
    sys.exit("ETHOS_TEST_PASSWORD is not set")


def main() -> int:
    failures = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    wait_api(BASE)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(60_000)

        # Login
        page.goto(BASE, wait_until="domcontentloaded", timeout=60_000)
        overlay = page.locator("#loginOverlay")
        if overlay.is_visible():
            page.fill('[data-testid="login-username"]', USER)
            page.fill('[data-testid="login-password"]', PASS)
            page.click('[data-testid="login-submit"]')
            overlay.wait_for(state="hidden", timeout=120_000)

        # Open Services
        drawer_btn = page.locator('[data-testid="topbar-app-drawer-btn"]')
        drawer = page.locator('[data-testid="app-drawer-panel"]')
        drawer_btn.wait_for(state="visible", timeout=60_000)
        for _ in range(60):
            if drawer.is_visible():
                break
            drawer_btn.click()
            page.wait_for_timeout(250)
        drawer.wait_for(state="visible", timeout=60_000)
        page.click('[data-testid="drawer-item-services"]')
        page.locator('[data-testid="window-services"]').wait_for(state="visible", timeout=10_000)

        # Wait for table rows
        wait_for_js(
            page, "() => document.querySelectorAll('[data-testid=services-table] tbody tr').length > 0", timeout=20_000
        )

        # Intercept service action requests to delay them
        def handle_route(route):
            # Delay response by 2 seconds to allow UI check
            route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

        # We'll use a flag to delay only once
        delayed = {"done": False}

        def route_handler(route):
            if (
                "/api/containers/" in route.request.url
                and route.request.method == "POST"
                and "/action" in route.request.url
            ):
                if not delayed["done"]:
                    delayed["done"] = True
                    # Wait 2 seconds before responding
                    import threading

                    def respond():
                        time.sleep(2)
                        route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

                    threading.Thread(target=respond, daemon=True).start()
                    return
            if (
                "/api/systemd/" in route.request.url
                and route.request.method == "POST"
                and "/action" in route.request.url
            ):
                if not delayed["done"]:
                    delayed["done"] = True
                    import threading

                    def respond():
                        time.sleep(2)
                        route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

                    threading.Thread(target=respond, daemon=True).start()
                    return
            route.continue_()

        page.route("**/api/**", route_handler)

        # Find first action button
        btn = page.locator("[data-testid=services-table] [data-service-action]").first
        btn_text = (btn.inner_text() or "").lower()
        # Choose a button that is likely safe to trigger (restart/stop)
        # We'll just use the first one
        check("action button present", btn.count() == 1)

        # Click button to open confirm
        btn.click()
        modal_ok = page.locator('[data-testid="ethos-modal-ok"]')
        try:
            modal_ok.wait_for(state="visible", timeout=5_000)
            check("confirm dialog appears", True)
        except Exception as e:
            check("confirm dialog appears", False, str(e))
            browser.close()
            return 1

        # Before confirming, button should be enabled
        is_enabled_before = btn.evaluate("el => !el.disabled")
        check("button enabled before confirm", is_enabled_before)

        # Confirm action
        modal_ok.click()

        # Wait a short moment for UI to update (in-flight state)
        page.wait_for_timeout(300)

        # Check button is now disabled
        is_disabled = btn.evaluate("el => el.disabled === true")
        check("button disabled during in-flight request", is_disabled, f"disabled={is_disabled}")

        # Check status cell shows Working…
        row = btn.evaluate("el => el.closest('tr')")
        # Use page.evaluate to get status text
        status_text = page.evaluate(
            """() => {
                const btn = document.querySelector('[data-testid=services-table] [data-service-action]');
                if (!btn) return null;
                const row = btn.closest('tr');
                if (!row) return null;
                const statusCell = row.querySelector('[data-testid^=\"services-status-\"]');
                if (!statusCell) return null;
                const tag = statusCell.querySelector('.ui-tag');
                return tag ? tag.innerText : null;
            }"""
        )
        check("status shows Working…", status_text and "Working" in status_text, f"status='{status_text}'")

        # Wait for request to complete
        page.wait_for_timeout(2500)

        # After completion, button should be re-enabled (or row refreshed)
        is_enabled_after = btn.evaluate("el => !el.disabled")
        check("button re-enabled after request", is_enabled_after)

        browser.close()

    if failures:
        print(f"\nRESULT: FAIL ({len(failures)} failed): {', '.join(failures)}")
        return 1
    print("\nRESULT: PASS (all checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
