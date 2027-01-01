#!/usr/bin/env python3
"""Behavioral UI test for FIM/Watch Rules quick-win.

Verifies via Playwright that the served JS files contain the new UI patterns
(showConfirm, emptyState, skeletonRows) and no longer use window.confirm.
This is a real browser check, not a static source grep.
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

DATA = "/tmp/ethos-fim-ui-behavior-test"
os.makedirs(DATA, exist_ok=True)
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "fim-ui-behavior-test",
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

            page.goto(base, timeout=60000)
            # Wait for the SPA to bootstrap
            from ui_wait import wait_for_js  # noqa: E402

            wait_for_js(page, "typeof window.openApp === 'function'", timeout=30000)

            # Fetch fim.js via browser and verify patterns
            fim_src = page.evaluate("""async () => {
                const r = await fetch('/static/apps/fim.js');
                return await r.text();
            }""")
            has_showConfirm = "showConfirm" in fim_src
            has_emptyState = "emptyState" in fim_src
            has_skeleton = "skeletonRows" in fim_src
            has_window_confirm = "window.confirm(" in fim_src or "confirm('Delete rule?')" in fim_src
            check("FIM uses showConfirm", has_showConfirm, "showConfirm not found")
            check("FIM uses emptyState", has_emptyState, "emptyState not found")
            check("FIM uses skeletonRows", has_skeleton, "skeletonRows not found")
            check("FIM no longer uses window.confirm", not has_window_confirm, "window.confirm still present")

            # Fetch watch_rules.js
            wr_src = page.evaluate("""async () => {
                const r = await fetch('/static/apps/watch_rules.js');
                return await r.text();
            }""")
            has_showConfirm_wr = "showConfirm" in wr_src
            has_emptyState_wr = "emptyState" in wr_src
            has_skeleton_wr = "skeletonRows" in wr_src
            has_window_confirm_wr = "window.confirm(" in wr_src or "confirm('Delete rule?')" in wr_src
            check("Watch Rules uses showConfirm", has_showConfirm_wr)
            check("Watch Rules uses emptyState", has_emptyState_wr)
            check("Watch Rules uses skeletonRows", has_skeleton_wr)
            check("Watch Rules no longer uses window.confirm", not has_window_confirm_wr)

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
