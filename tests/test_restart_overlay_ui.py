#!/usr/bin/env python3
"""Playwright regression — Restart App must not reload while the old server is up (#751).

`POST /api/system/restart` answers before `os.execv`: `_stop_children_before_restart()`
keeps the OLD server serving for several seconds. `showRestartOverlay()` used to probe
every second and reload on any <500 response, so its first probe hit that old server and
reloaded mid-restart — the new process then came up underneath a freshly loaded page and
every API/WS call failed (broken UI). The Update flow never hit this because its overlay
only appears once the server is down or verified back up.

The fix passes `waitForDown: true` (topbar + Storage restart): the overlay must wait until
the server actually stops before treating a successful probe as "back up". This test
intercepts `/api/system/status` and simulates the restart timeline:

  phase "up"   — old server still answering  → the page MUST NOT reload here
  phase "down" — probes fail                 → overlay waits ("Waiting for server…")
  phase "up"   — new server answering        → the page reloads and recovers

The failure path (server never goes down → "Server did not restart" + retry button) is the
same mechanism the Reboot flow has used since #423 and is not re-exercised here (it would
add DOWN_TIMEOUT=60 s to the suite).

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_restart_overlay_ui.py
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
DATA = tempfile.mkdtemp(prefix="ethos-restart-overlay-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "restart-overlay-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper — TP001)

sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []

# Phase of the simulated server timeline, read by the /api/system/status route handler.
STATE = {"phase": "up"}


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
            pass  # connection refused / timeout while the server boots — keep polling
        time.sleep(0.3)
    return False


def _status_handler(route) -> None:
    """Simulate the server timeline for the overlay's health probe (and app polling)."""
    if STATE["phase"] == "down":
        route.abort("connectionrefused")
    else:
        route.fulfill(status=200, content_type="application/json", body='{"ok":true}')


def _marker_alive(page) -> bool:
    """True while the page has NOT reloaded (the marker dies with the JS context)."""
    try:
        return page.evaluate("() => window.__noReloadMarker === 'alive'") is True
    except Exception:
        return False  # navigation in flight — treat as "not alive"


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
            # The restart POST never touches the real server — the timeline is simulated.
            context.route(
                "**/api/system/restart",
                lambda route: route.fulfill(
                    status=200, content_type="application/json", body='{"status":"restarting"}'
                ),
            )
            context.route("**/api/system/status", _status_handler)

            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("() => { window.__noReloadMarker = 'alive'; }")

            # Drive the real UI: topbar menu → Restart App → confirm dialog.
            page.click('[data-testid="topbar-user-menu-btn"]')
            page.click('[data-testid="topbar-restart-app"]')
            page.wait_for_selector('[data-testid="ethos-modal-ok"]', timeout=5000)
            page.click('[data-testid="ethos-modal-ok"]')

            # The overlay must appear …
            page.wait_for_selector("#restartOverlay", timeout=5000)
            check("restart overlay appears after confirm", True)

            # … and MUST NOT reload while the old server still answers (the #751 bug:
            # the first probe hit the old server and reloaded ~1 s after the click).
            # Hold phase "up" well past the old code's first-probe reload window.
            time.sleep(3.0)
            check("no premature reload while the old server is still up", _marker_alive(page))
            hint = page.text_content("#restartOverlayHint") or ""
            check(
                "overlay waits for the server to stop (down-wait phase)",
                "Waiting for the server to stop" in hint,
                f"hint={hint!r}",
            )

            # Server goes down → overlay keeps waiting, still no reload.
            STATE["phase"] = "down"
            time.sleep(2.5)
            check("no reload while the server is down", _marker_alive(page))
            check("overlay still visible while down", page.locator("#restartOverlay").count() == 1)

            # New server answers → the overlay reloads the page once, and it recovers.
            STATE["phase"] = "up"
            try:
                wait_for_js(page, "() => window.__noReloadMarker === undefined", timeout=15000)
                check("page reloads after the new server is back", True)
            except AssertionError as exc:
                check("page reloads after the new server is back", False, str(exc))
            wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
            check("UI recovered after the restart reload", True)

            # The reloaded page must not be stuck on the overlay.
            time.sleep(1.0)
            check("overlay gone after recovery", page.locator("#restartOverlay").count() == 0)

            check("no page errors", not errors, "; ".join(errors[:5]))
            context.close()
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