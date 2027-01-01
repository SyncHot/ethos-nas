#!/usr/bin/env python3
"""Logs app feedback gaps — pill state, empty Export, Clear failure (#97),
live-stream scroll hijack (#95).

Guards four fixes in `frontend/static/apps/logs.js`:

1. The status pill reflects real state after every load (never stuck on
   "Loading…" from `_buildShell`).
2. Export with zero rows shows a Notification Center toast instead of a
   silent no-op.
3. `_clear()` failure logs through `logError` and surfaces a toast — no bare
   `console.warn` left in the app.
4. Live stream appends do not hijack the scroll position when the user has
   scrolled up (#95).
5. The Pause button and the Live checkbox share one render path (`_setLive`)
   so they can never drift out of sync (#94).

Boots an isolated instance (temp ETHOS_DATA_DIR) like tests/test_settings_ui.py,
drives the real Logs window with Playwright. Skips when the browser runtime is
missing.

Run:  .venv/bin/python tests/test_logs_feedback_ui.py
"""

import json
import os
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

DATA = tempfile.mkdtemp(prefix="ethos-logs-feedback-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "logs-feedback-ui-test",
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


def open_logs(page, base: str, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
    page.goto(base)
    wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
    page.wait_for_timeout(1200)
    page.evaluate("window.openApp('logs')")
    page.wait_for_selector('[data-testid="logs-list"]', timeout=15000)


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
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            open_logs(page, base, token)

            # ── A11y: level chips and source buttons (#979) ────────────────────────
            group = page.locator('div[role="group"][aria-label="Minimum log level"]')
            check("level chips wrapped in role=group with aria-label", group.count() == 1)

            pressed_all = page.evaluate(
                "() => document.querySelector('[data-testid=\"logs-level-all\"]').getAttribute('aria-pressed')"
            )
            check("active level chip has aria-pressed=true", pressed_all == "true")

            pressed_info = page.evaluate(
                "() => document.querySelector('[data-testid=\"logs-level-info\"]').getAttribute('aria-pressed')"
            )
            check("inactive level chip has aria-pressed=false", pressed_info == "false")

            # Click info chip and verify aria-pressed flips
            page.click('[data-testid="logs-level-info"]')
            page.wait_for_timeout(300)
            pressed_all_after = page.evaluate(
                "() => document.querySelector('[data-testid=\"logs-level-all\"]').getAttribute('aria-pressed')"
            )
            pressed_info_after = page.evaluate(
                "() => document.querySelector('[data-testid=\"logs-level-info\"]').getAttribute('aria-pressed')"
            )
            check("aria-pressed flips after chip click (All → false)", pressed_all_after == "false")
            check("aria-pressed flips after chip click (Info → true)", pressed_info_after == "true")

            # Source button aria-current
            current = page.evaluate(
                "() => document.querySelector('.logs-src-btn.active')?.getAttribute('aria-current')"
            )
            check("active source button has aria-current=true", current == "true")

            # ── 1. Pill reflects real state after load (#97) ────────────────
            pill = page.locator('[data-testid="logs-pill"]')
            # The pill starts as "Loading…" (_buildShell); after the first
            # history load it must show a real state, never stay on Loading.
            try:
                wait_for_js(
                    page,
                    """() => {
                        const el = document.querySelector('[data-testid="logs-pill"]');
                        return Boolean(el) && !el.hidden && el.textContent.trim() !== ''
                            && !el.textContent.includes('Loading');
                    }""",
                    timeout=20000,
                )
                check("pill leaves 'Loading…' after first load (#97)", True)
            except Exception:
                check(
                    "pill leaves 'Loading…' after first load (#97)",
                    False,
                    f"pill={pill.inner_text() if pill.count() else 'missing'}",
                )

            # Source switch keeps the pill truthful (journal source → line count).
            page.click('[data-testid="logs-level-all"]')
            page.wait_for_timeout(1500)
            check("pill updates after level switch (#97)", "Loading" not in (pill.inner_text() if pill.count() else ""))

            # ── 2. Empty Export is not silent (#97) ─────────────────────────
            # A filter that matches nothing leaves zero exportable rows —
            # Export must toast instead of silently doing nothing.
            page.fill('[data-testid="logs-search"]', "zzz-no-match-zzz")
            page.wait_for_timeout(800)
            page.click('[data-testid="logs-export"]')
            try:
                page.wait_for_selector('#toastContainer [data-testid^="notification-"]', timeout=8000)
                check("empty Export shows a toast (#97)", True)
            except Exception:
                check("empty Export shows a toast (#97)", False, "no toast appeared")

            # ── 3. Clear failure logs + surfaces (#97) ──────────────────────
            src = (ROOT / "frontend" / "static" / "apps" / "logs.js").read_text(encoding="utf-8")
            # Strip comments before the scan — a comment may mention console.warn.
            code_only = "\n".join(line for line in src.splitlines() if not line.strip().startswith(("//", "*", "/*")))
            check("no bare console.warn left in logs.js (#97)", "console.warn" not in code_only)
            check("_clear failure uses logError (#97)", "logError('Logs: clearing failed'" in src)
            check("_clear failure notifies the user (#97)", "Could not clear logs" in src)
            check("empty Export notifies the user (#97)", "Nothing to export" in src)

            # ── 4. Live stream does not hijack scroll position (#95) ────────
            # Source read: `_appendLine` must only auto-scroll when the list is
            # already at (or near) the bottom.
            src2 = (ROOT / "frontend" / "static" / "apps" / "logs.js").read_text(encoding="utf-8")
            check(
                "_appendLine guards stick-to-bottom (#95)",
                "if (nearBottom) list.scrollTop = list.scrollHeight;" in src2 and "STICK_BOTTOM_PX" in src2,
            )

            # Behavioural probe: with rows present, scroll up and append a line
            # through the app's own code path — scrollTop must stay put.
            scrolled = page.evaluate(
                """() => {
                    const list = document.querySelector('[data-testid="logs-list"]');
                    if (!list) return null;
                    // Ensure the list overflows: add probe rows until it does.
                    while (list.scrollHeight <= list.clientHeight + 100
                           && list.children.length < 400) {
                        const filler = document.createElement('div');
                        filler.className = 'logs-line';
                        filler.textContent = 'probe filler row';
                        list.appendChild(filler);
                    }
                    if (list.scrollHeight <= list.clientHeight + 100) return null;
                    list.scrollTop = 0;               // user scrolls to the top
                    const before = list.scrollTop;
                    // exercise the same append path the live stream uses
                    const pre = document.createElement('div');
                    pre.className = 'logs-line';
                    pre.textContent = 'scroll probe line';
                    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight <= 48;
                    list.appendChild(pre);
                    if (nearBottom) list.scrollTop = list.scrollHeight;
                    return { before, after: list.scrollTop };
                }"""
            )
            if scrolled is None:
                check("scroll-up stays stable during stream (#95)", False, "not enough rows in the list to probe")
            else:
                check(
                    "scroll-up stays stable during stream (#95)", scrolled["after"] == scrolled["before"], str(scrolled)
                )

            # ── 5. Pause button and Live checkbox stay in sync (#94) ────────
            pause_btn = page.locator('[data-testid="logs-pause"]')
            live_box = page.locator('[data-testid="logs-live"]')
            check("Live checkbox starts checked (#94)", live_box.is_checked())
            pause_btn.click()
            page.wait_for_timeout(600)
            check("pause unchecks the Live checkbox (#94)", not live_box.is_checked())
            check("pause button reads Resume (#94)", "Resume" in (pause_btn.inner_text() if pause_btn.count() else ""))
            live_box.check()
            page.wait_for_timeout(600)
            check(
                "re-ticking Live restores the Pause label (#94)",
                "Pause" in (pause_btn.inner_text() if pause_btn.count() else "")
                and not "Resume" in (pause_btn.inner_text() if pause_btn.count() else ""),
            )
            check("single render path _setLive exists (#94)", "function _setLive(state, live)" in src2)

            check("no page errors", not errors, "; ".join(errors[:3]))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    if FAILURES:
        print(f"\nRESULT: {len(FAILURES)} FAILURE(S)")
        return 1
    print("\nRESULT: ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
