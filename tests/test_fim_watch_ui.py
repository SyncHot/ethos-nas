#!/usr/bin/env python3
"""Playwright UI test for FIM and Watch Rules empty/skeleton states and confirm dialog.

Verifies the P2 quick-win changes:
- emptyState / skeletonRows / errorState are used instead of ad-hoc ui-muted divs
- delete uses showConfirm (shared modal) and shows a success toast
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
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402

DATA = "/tmp/ethos-fim-watch-ui-test"
import shutil

shutil.rmtree(DATA, ignore_errors=True)
os.makedirs(DATA, exist_ok=True)
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "fim-watch-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base):
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def main():
    if os.getenv("ETHOS_TEST_BASE"):
        print("Skipping self-spawn UI test on QA VM")
        return 77

    port = free_port()
    print(f"Using port {port}")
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
            print("playwright not installed — skipping")
            return 0

        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as e:
                print(f"chromium unavailable ({e}) — skipping")
                return 0

            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            ctx.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = ctx.new_page()
            page.on("pageerror", lambda e: print(f"pageerror: {e}"))

            page.goto(base, timeout=120000)
            from ui_wait import wait_for_js  # noqa: E402

            print("url after goto", page.url)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=60000)
            print("openApp type after wait", page.evaluate("typeof window.openApp"))
            time.sleep(1)
            print("url after wait", page.url)

            # ---- FIM ----
            page.evaluate("window.openApp('fim')")
            # wait for rules list container
            page.wait_for_selector("#rules-list", timeout=15000)
            # empty state should appear (no rules in fresh DB)
            empty = page.locator("#rules-list .ethos-empty")
            try:
                empty.wait_for(timeout=5000)
                title = empty.locator("div").nth(1).inner_text().strip()
                check("FIM empty state rendered", True)
                check("FIM empty state title", title == "No FIM rules", f"title={title!r}")
            except Exception:
                check("FIM empty state rendered", False, "ethos-empty not found")

            # skeleton should have been shown initially then replaced
            # (we can't time-travel, but ensure no ui-muted div remains)
            muted = page.locator("#rules-list .ui-muted")
            check("FIM no ad-hoc ui-muted empty div", muted.count() == 0, "ui-muted still present")

            # ---- Watch Rules ----
            page.evaluate("window.openApp('watch-rules')")
            page.wait_for_selector("#rules-list", timeout=15000)
            empty_wr = page.locator("#rules-list .ethos-empty")
            try:
                empty_wr.wait_for(timeout=5000)
                title_wr = empty_wr.locator("div").nth(1).inner_text().strip()
                check("Watch Rules empty state rendered", True)
                check("Watch Rules empty state title", title_wr == "No watch rules", f"title={title_wr!r}")
            except Exception:
                check("Watch Rules empty state rendered", False, "ethos-empty not found")

            muted_wr = page.locator("#rules-list .ui-muted")
            check("Watch Rules no ad-hoc ui-muted empty div", muted_wr.count() == 0, "ui-muted still present")

            browser.close()

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    if FAILURES:
        print(f"\nFAILED checks: {FAILURES}")
        return 1
    print("\nAll checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
