#!/usr/bin/env python3
"""Logins tab filter toggles refresh in place (#87).

Boots an isolated EthOS instance, opens Access Control → Failed Logins and
checks that the hours filter and the "Load 50 more" button use the in-place
refresh pattern (intrusions, #85) instead of `shell.setActive('logins')`:

  • no `.ethos-skel` / `.ethos-skeleton` flash after the first load,
  • the rendered toolbar/content persists during the refresh,
  • exactly one failed-logins fetch per toggle.

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_logins_inplace_ui.py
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
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-logins-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "logins-ui-test",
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


# Records every skeleton node added to the DOM after installation — the old
# setActive('logins') remount inserts skeletonRows() synchronously, so any hit
# means the toggle flashed a skeleton instead of refreshing in place.
_SKEL_OBSERVER = """
() => {
    window.__skelAdds = 0;
    const sel = '.ethos-skel,.ethos-skeleton,.ethos-skeleton-row';
    new MutationObserver((muts) => {
        for (const m of muts) {
            for (const n of m.addedNodes) {
                if (n.nodeType !== 1) continue;
                if (n.matches(sel) || n.querySelector(sel)) window.__skelAdds++;
            }
        }
    }).observe(document.body, { childList: true, subtree: true });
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
                browser = playwright.chromium.launch()
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            fetches: list[str] = []
            page.on(
                "request",
                lambda req: fetches.append(req.url) if "/api/security/failed-logins" in req.url else None,
            )

            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('security')")
            page.wait_for_selector('[data-testid="window-security"]', timeout=15000)
            page.click('[data-testid="sec-tab-logins"]')
            # First load must complete before the observer goes in, so its own
            # skeleton does not count as a toggle flash.
            page.wait_for_selector('[data-testid="sec-logins-hours"]', timeout=15000)
            page.evaluate(_SKEL_OBSERVER)
            # The listener was installed before the first load — offset past it.
            baseline = len(fetches)

            # ── hours toggle ──
            page.select_option('[data-testid="sec-logins-hours"]', "6")
            skel_now = page.evaluate("document.querySelectorAll('.ethos-skeleton').length")
            check("hours toggle shows no skeleton flash", skel_now == 0, f"{skel_now} skeleton node(s)")
            toolbar_now = page.locator('[data-testid="sec-logins-hours"]').count()
            check("hours toggle keeps rendered content during refresh", toolbar_now == 1)
            page.wait_for_timeout(900)
            check(
                "hours toggle fires exactly one fetch",
                len(fetches) - baseline == 1,
                f"{len(fetches) - baseline} fetch(es)",
            )
            skel_adds = page.evaluate("window.__skelAdds")
            check("no skeleton added anywhere during refresh", skel_adds == 0, f"{skel_adds} addition(s)")
            value = page.input_value('[data-testid="sec-logins-hours"]')
            check("hours filter state persists after in-place reload", value == "6", value)
            check(
                "refresh fetch carries the new hours",
                fetches and "hours=6" in fetches[-1],
                fetches[-1] if fetches else "no fetch",
            )

            # ── "Load 50 more" toggle ──
            page.click('[data-testid="sec-logins-more"]')
            page.wait_for_timeout(900)
            check(
                "more toggle fires exactly one extra fetch",
                len(fetches) - baseline == 2,
                f"{len(fetches) - baseline} fetch(es)",
            )
            skel_adds = page.evaluate("window.__skelAdds")
            check("no skeleton added on more toggle", skel_adds == 0, f"{skel_adds} addition(s)")
            check(
                "more fetch keeps hours and raises limit",
                len(fetches) - baseline == 2 and "hours=6" in fetches[-1] and "limit=100" in fetches[-1],
                fetches[-1] if fetches else "no fetch",
            )
            check(
                "toolbar still rendered after both toggles",
                page.locator('[data-testid="sec-logins-hours"]').count() == 1,
            )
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
