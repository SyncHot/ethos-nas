#!/usr/bin/env python3
"""Playwright regression — clicking a taskbar item must focus ITS window.

Bug (ethos-nas #6): with several windows open, every taskbar item focused the
same window. Root cause was a `var` closure in `renderTaskbar()`: the loop
declared `var targetEl = w.element`, so all `btn.onclick` closures shared one
function-scoped binding that, after the loop, pointed at the LAST window.
Clicking any item then focused (or minimized) that same window instead of the
one whose icon was clicked.

The test boots an isolated instance (throwaway ETHOS_DATA_DIR, test-only JWT
secret — no credentials needed), opens two File Manager windows (a
multi-window app), clicks the taskbar item carrying the FIRST window's
`data-win-id`, and asserts the first window — not the second — ends up focused.

Run: .venv/bin/python tests/test_taskbar_focus.py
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
DATA = tempfile.mkdtemp(prefix="ethos-taskbar-focus-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "taskbar-focus-test",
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


JS_TASKBAR_FOCUS = """
async () => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));

    window.openApp('files');
    await sleep(800);
    window.openApp('files');
    await sleep(2000);

    const wins = [...document.querySelectorAll('.app-window')]
        .filter(w => w.querySelector('.fm-container'));
    if (wins.length < 2) return { error: 'expected two windows, got ' + wins.length };
    const [first, second] = wins;

    // The structural render (renderTaskbar) runs on every open — that is where the
    // broken closure lived. Click the item bound to the FIRST window's id.
    const items = [...document.querySelectorAll('.taskbar-item[data-win-id]')];
    const item = items.find(el => el.dataset.winId === first.id);
    if (!item) return { error: 'no taskbar item for ' + first.id, items: items.map(el => el.dataset.winId) };

    item.click();
    await sleep(400);

    const focused = document.querySelector('.app-window.focused');
    return {
        firstId: first.id,
        secondId: second.id,
        focusedId: focused ? focused.id : null,
        items: items.length,
    };
}
"""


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
                browser = playwright.chromium.launch(headless=True)
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1600, "height": 900})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script(
                f"localStorage.setItem('token', {json.dumps(token)});"
                "localStorage.setItem('ethos-fm-last-path', '/home');"
            )
            try:
                page.goto(base, wait_until="domcontentloaded")
                page.wait_for_selector("#taskbar", timeout=20_000)
                page.wait_for_timeout(800)

                result = page.evaluate(JS_TASKBAR_FOCUS)
                check("two windows opened", not result.get("error"), result.get("error") or json.dumps(result))

                if not result.get("error"):
                    check("one taskbar item per window", result.get("items", 0) >= 2, json.dumps(result))
                    check(
                        "clicking the first item focuses the FIRST window",
                        result.get("focusedId") == result.get("firstId"),
                        f"focused={result.get('focusedId')} expected={result.get('firstId')}",
                    )

                check("no page errors", not errors, "; ".join(errors[:3]))
            finally:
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
