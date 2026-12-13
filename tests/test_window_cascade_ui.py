#!/usr/bin/env python3
"""Playwright regression — cascaded window placement must stay inside the viewport.

Bug #50: `openApp()` staggered new windows by `40 + ((counter-1) % 5) * 25` px but
clamped the left edge with a fixed `vw - 300` margin, while windows are up to 1100 px
wide. On every 5th open the right edge passed the viewport (e.g. x=360 + w=1100 at
vw=1440 → 20 px off-screen; worse below ~1540 px viewports).

The test opens 6 windows in sequence at 1280×800, 1440×900 and 1920×1080 and asserts
every `.app-window` rect satisfies `left >= 0 && left + width <= innerWidth`.

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_window_cascade_ui.py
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
DATA = tempfile.mkdtemp(prefix="ethos-cascade-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "cascade-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []

# Lightweight single-pane apps — no heavy listing, safe to open six at a time.
APPS = ["overview", "network", "processes", "smart", "cron", "search"]
VIEWPORTS = [(1280, 800), (1440, 900), (1920, 1080)]

# Every .app-window must satisfy this against the live viewport.
RECT_CHECK_JS = """
() => {
  const vw = window.innerWidth;
  const bad = [];
  for (const el of document.querySelectorAll('.app-window')) {
    const r = el.getBoundingClientRect();
    if (r.left < 0 || r.left + r.width > vw) {
      bad.push({ id: el.id, left: Math.round(r.left), width: Math.round(r.width), vw });
    }
  }
  return { vw, count: document.querySelectorAll('.app-window').length, bad };
}
"""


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

            context = browser.new_context(viewport={"width": VIEWPORTS[0][0], "height": VIEWPORTS[0][1]})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            page.wait_for_function("typeof window.openApp === 'function'", timeout=20000)
            page.wait_for_timeout(1200)

            for width, height in VIEWPORTS:
                page.set_viewport_size({"width": width, "height": height})
                # Fresh page per viewport: non-multi-window apps would otherwise
                # just focus the already-open window and never re-run placement.
                page.reload()
                page.wait_for_function("typeof window.openApp === 'function'", timeout=20000)
                page.wait_for_timeout(1200)
                for app_id in APPS:
                    page.evaluate(f"window.openApp({json.dumps(app_id)})")
                    page.wait_for_timeout(450)

                result = page.evaluate(RECT_CHECK_JS)
                label = f"{width}×{height}"
                check(f"{label}: {result['count']} windows open", result["count"] >= 6, str(result["count"]))
                check(
                    f"{label}: every window inside the viewport",
                    not result["bad"],
                    json.dumps(result["bad"][:4]),
                )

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
