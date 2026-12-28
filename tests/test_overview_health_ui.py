#!/usr/bin/env python3
"""Overview app → Health monitor panel smoke (#617).

The Settings → Health section (status, run-check-now, threshold config) moved
into the core Overview app as the "Health monitor" panel. Boots an isolated
EthOS instance, opens Overview and checks the panel renders through the real
UI (mountShell loader path), the manual check fires POST /api/health/check-now
and the threshold save fires PUT /api/health/config — with no page errors.

Requires Playwright. Skips when the browser runtime is missing.
Run:  .venv/bin/python tests/test_overview_health_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-overview-health-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "overview-health-test",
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
            page.evaluate("window.openApp('overview')")
            page.wait_for_selector('[data-testid="window-overview"]', timeout=15000)

            # The health panel starts as a skeleton — wait for the async fill.
            wait_for_js(page, "() => !!document.querySelector('[data-action=\"health-run\"]')", 20000)
            check("health panel renders", page.locator('[data-testid="overview-health-panel"]').count() == 1)
            check(
                "summary line renders",
                page.locator('[data-testid="overview-health-panel"] .ui-toolbar p.ui-muted').count() == 1,
            )
            check(
                "check rows render (ok/offline/warn)",
                page.locator('[data-testid="overview-health-panel"] .ui-list-row').count() >= 1,
            )

            # Threshold config fields moved over from Settings → Maintenance.
            for field in ("healthCfgWarn", "healthCfgMemWarn", "healthCfgTempWarn", "healthCfgInterval"):
                check(
                    f"threshold field {field} renders",
                    page.locator(f'#{field}').count() == 1,
                )
            check("save button renders", page.locator('[data-testid="health-cfg-save"]').count() == 1)
            check("reset button renders", page.locator('[data-action="health-reset"]').count() == 1)

            # Manual check: POST /api/health/check-now, then the panel re-renders.
            with page.expect_response(
                lambda r: "/api/health/check-now" in r.url and r.request.method == "POST", timeout=30000
            ) as resp_info:
                page.click('[data-action="health-run"]')
            check("run-check fires POST check-now", resp_info.value.status == 200, str(resp_info.value.status))
            # The handler re-renders the panel (fresh enabled button) — wait for
            # that before touching the form, or the fill lands on the old DOM.
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-action=\"health-run\"]'); return b && !b.disabled; }",
                30000,
            )
            check("panel re-renders after check", page.locator('[data-action="health-run"]').count() == 1)

            # Threshold save: set a value, PUT /api/health/config, panel re-renders.
            page.fill("#healthCfgWarn", "95")
            with page.expect_response(
                lambda r: "/api/health/config" in r.url and r.request.method == "PUT", timeout=20000
            ) as resp_info:
                page.click('[data-testid="health-cfg-save"]')
            check("save fires PUT health config", resp_info.value.status == 200, str(resp_info.value.status))
            wait_for_js(
                page,
                "() => { const b = document.querySelector('[data-testid=\"health-cfg-save\"]'); return b && !b.disabled; }",
                20000,
            )
            value = page.input_value("#healthCfgWarn")
            check("saved threshold persists after re-render", value == "95", value)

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