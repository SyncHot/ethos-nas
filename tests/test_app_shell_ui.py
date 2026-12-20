#!/usr/bin/env python3
"""Core app shell smoke — every desktop window renders on the shared shell.

Boots an isolated EthOS instance, opens each registered app and checks:
  • the window exists and no page error was raised,
  • migrated apps render `.ui-shell`,
  • multi-section apps render a 218 px rail,
  • single-pane apps render no rail.

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_app_shell_ui.py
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
from ui_wait import wait_for_js

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-shell-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "shell-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []

# app id -> 'rail' | 'single' | 'exception'
APPS = {
    "overview": "single",
    "storage": "rail",
    "network": "single",
    "security": "rail",
    "settings": "rail",
    "packages": "rail",
    "logs": "rail",
    "processes": "single",
    "services": "single",
    "smart": "single",
    "cron": "single",
    "search": "single",
    "shared-links": "single",
    "files": "exception",
    "terminal": "exception",
}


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
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
            page.wait_for_timeout(1200)

            # Topbar resource chip (#137): live CPU/RAM/uptime + Process Manager entry.
            page.locator("#topbar-proc-btn").wait_for(state="visible", timeout=10000)
            check("topbar shows the resource chip", page.locator("#topbar-proc-btn").is_visible())
            wait_for_js(
                page,
                "() => /^\\d+%$/.test(document.getElementById('topbar-cpu')?.textContent || '')"
                " && /^\\d+%$/.test(document.getElementById('topbar-ram')?.textContent || '')"
                " && !!document.getElementById('topbar-uptime')?.textContent"
                " && document.getElementById('topbar-uptime').textContent !== '—'",
                timeout=15000,
            )
            cpu_txt = page.locator("#topbar-cpu").text_content() or ""
            ram_txt = page.locator("#topbar-ram").text_content() or ""
            up_txt = page.locator("#topbar-uptime").text_content() or ""
            check(
                "topbar chip shows CPU/RAM/uptime",
                cpu_txt.endswith("%") and ram_txt.endswith("%") and bool(up_txt) and up_txt != "—",
                f"cpu={cpu_txt} ram={ram_txt} up={up_txt}",
            )
            page.locator("#topbar-proc-btn").click()
            try:
                page.locator('[data-testid="window-processes"]').wait_for(timeout=15000)
                check("topbar chip opens Process Manager", True)
            except Exception as exc:
                check("topbar chip opens Process Manager", False, str(exc)[:150])

            for app_id, shape in APPS.items():
                page.evaluate(f"window.openApp({json.dumps(app_id)})")
                window = page.locator(f'[data-testid="window-{app_id}"]')
                try:
                    window.wait_for(timeout=15000)
                except Exception:
                    check(f"{app_id} opens", False, "window did not appear")
                    continue
                page.wait_for_timeout(700)
                check(f"{app_id} opens", window.count() == 1)

                if shape == "exception":
                    continue

                shell = window.locator(".ui-shell")
                check(f"{app_id} uses the shared shell", shell.count() == 1)
                if shape == "rail":
                    rail = window.locator('[data-testid$="-rail"]')
                    width = rail.evaluate("el => getComputedStyle(el).width") if rail.count() else ""
                    check(f"{app_id} rail is 218 px", width == "218px", width)
                else:
                    check(f"{app_id} has no rail", window.locator('[data-testid$="-rail"]').count() == 0)

            # #139: Details must open above the table inside the window viewport,
            # not far below a 100+ row table where it looks like nothing happened.
            page.evaluate("window.openApp('processes')")
            page.wait_for_timeout(300)
            proc_win = page.locator('[data-testid="window-processes"]')
            detail_btn = proc_win.locator("[data-proc-detail]").first
            try:
                detail_btn.wait_for(timeout=15000)
                detail_btn.evaluate("el => el.click()")
                proc_win.locator('[data-testid="proc-detail"]').wait_for(timeout=5000)
                geom = page.evaluate("""() => {
                  const win = document.querySelector('[data-testid="window-processes"]');
                  const panel = win.querySelector('[data-testid="proc-detail"]');
                  const table = win.querySelector('#procTableWrap');
                  const pr = panel.getBoundingClientRect();
                  const tr = table.getBoundingClientRect();
                  return { top: pr.top, bottom: pr.bottom, tableTop: tr.top,
                           vh: window.innerHeight, h: pr.height };
                }""")
                check(
                    "Details panel is visible above the table (#139)",
                    geom["h"] > 0 and geom["top"] < geom["tableTop"] and 0 <= geom["top"] < geom["vh"],
                    str(geom),
                )
            except Exception as exc:
                check("Details panel is visible above the table (#139)", False, str(exc)[:150])

            # #49: 'systemd' was merged into Service Manager in v2.29.0 —
            # openApp('systemd') must focus the services window via the
            # APP_ID_ALIASES entry (app.js); there is no window-systemd.
            page.evaluate("window.openApp('systemd')")
            try:
                page.locator('[data-testid="window-services"]').wait_for(timeout=15000)
                check("systemd alias opens the services window", True)
            except Exception as exc:
                check("systemd alias opens the services window", False, str(exc)[:150])

            # #50 regression: every opened window must stay inside the viewport.
            rect_bad = page.evaluate("""
                () => {
                  const vw = window.innerWidth;
                  const bad = [];
                  for (const el of document.querySelectorAll('.app-window')) {
                    const r = el.getBoundingClientRect();
                    if (r.left < 0 || r.left + r.width > vw) bad.push(el.id);
                  }
                  return bad;
                }
            """)
            check("all windows inside the viewport (#50)", not rect_bad, "; ".join(rect_bad[:4]))

            check("no page errors", not errors, "; ".join(errors[:5]))

            # Non-admin: the Firewall & Access Control app is admin-only, so it
            # must not appear in the drawer or open a window (the API still 403s).
            user_token = _create_token("user", "user", "user")
            user_context = browser.new_context(viewport={"width": 1440, "height": 900})
            user_context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            user_page = user_context.new_page()
            user_errors = []
            user_page.on("pageerror", lambda exc: user_errors.append(str(exc)))
            user_page.goto(base)
            wait_for_js(user_page, "() => typeof window.openApp === 'function'", timeout=20000)
            # #215: real UI interaction — the drawer opens via the topbar
            # button (the window._openDrawer test hook is gone).
            user_page.locator("#topbar-app-drawer-btn").click()
            user_page.wait_for_selector('[data-testid="drawer-item-overview"]', timeout=10000)
            check(
                "non-admin drawer hides security",
                user_page.locator('[data-testid="drawer-item-security"]').count() == 0,
            )
            check(
                "non-admin drawer hides cron (#89)",
                user_page.locator('[data-testid="drawer-item-cron"]').count() == 0,
            )
            wait_for_js(
                user_page,
                "() => document.getElementById('topbar-proc-btn')?.hidden === true",
                timeout=10000,
            )
            check(
                "non-admin topbar hides the resource chip",
                not user_page.locator("#topbar-proc-btn").is_visible(),
            )
            user_page.evaluate("window.openApp('security')")
            user_page.wait_for_timeout(600)
            check(
                "non-admin openApp('security') opens no window",
                user_page.locator('[data-testid="window-security"]').count() == 0,
            )
            user_page.evaluate("window.openApp('cron')")
            user_page.wait_for_timeout(600)
            check(
                "non-admin openApp('cron') opens no window (#89)",
                user_page.locator('[data-testid="window-cron"]').count() == 0,
            )
            user_page.evaluate("window.openApp('overview')")
            try:
                user_page.wait_for_selector('[data-testid="window-overview"]', timeout=15000)
            except Exception:
                pass
            check(
                "non-admin can still open overview", user_page.locator('[data-testid="window-overview"]').count() == 1
            )
            check("non-admin page has no errors", not user_errors, "; ".join(user_errors[:5]))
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
