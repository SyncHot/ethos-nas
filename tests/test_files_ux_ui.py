#!/usr/bin/env python3
"""Files app UX gaps (#45) — real-UI smoke for the three shipped ACs.

Boots an isolated EthOS instance, opens Files and drives the real UI:

  • list view renders Owner + Perm columns with per-file values (AC1),
  • folder Properties → "Calculate folder size" fills in bytes + item count (AC5),
  • the background context menu offers "Undo last move/rename", and a real
    cut → paste → Ctrl+Z round-trip restores the file at its origin (AC3).

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_files_ux_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-files-ux-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "files-ux-ui-test",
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


def wait_fs(predicate, timeout_s: float = 20.0) -> bool:
    """Bounded poll for a filesystem state (the move/undo ops are async)."""
    end = time.time() + timeout_s
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = _create_token("admin", "admin", "admin")

    # Fixture tree — the isolated server runs as this same user, so plain
    # filesystem setup is enough (no service-user ownership wrinkle here).
    fixture = tempfile.mkdtemp(prefix="ethos-fm-ux-")
    data_dir = os.path.join(fixture, "data")
    dest_dir = os.path.join(fixture, "dest")
    a_txt = os.path.join(fixture, "a.txt")
    os.makedirs(data_dir)
    os.makedirs(dest_dir)
    with open(a_txt, "w") as fh:
        fh.write("0123456789")
    with open(os.path.join(data_dir, "x.bin"), "wb") as fh:
        fh.write(b"x" * 100)
    with open(os.path.join(data_dir, "y.bin"), "wb") as fh:
        fh.write(b"y" * 250)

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
            page.evaluate("window.openApp('files')")
            page.wait_for_selector('[data-testid="window-files"]', timeout=15000)

            def goto_path(path: str) -> None:
                """Navigate through the real pathbar (Enter commits, fmPathInputKey)."""
                page.click('[data-testid="fm-path-edit"]')
                inp = page.locator(".fm-path-input")
                inp.wait_for(timeout=5000)
                inp.fill(path)
                inp.press("Enter")

            goto_path(fixture)
            page.wait_for_selector('[data-name="a.txt"]', timeout=10000)

            # ── AC1: Owner + Perm columns in list view ──
            page.click('[data-testid="fm-view-list"]')
            page.wait_for_selector("th.fm-col-owner", timeout=5000)
            check("list view has an Owner column", page.locator("th.fm-col-owner").count() >= 1)
            check("list view has a Perm column", page.locator("th.fm-col-perm").count() >= 1)
            row = page.locator('tr.fm-list-row[data-name="a.txt"]')
            owner_txt = (row.locator("td.fm-col-owner").inner_text() or "").strip()
            perm_txt = (row.locator("td.fm-col-perm").inner_text() or "").strip()
            check("a.txt row shows an owner", owner_txt not in ("", "—"), f"owner={owner_txt!r}")
            check(
                "a.txt row shows 3-digit permission bits",
                len(perm_txt) == 3 and perm_txt.isdigit(),
                f"perm={perm_txt!r}",
            )

            # ── AC5: on-demand folder size from Properties ──
            page.locator('tr.fm-list-row[data-name="data"]').click(button="right")
            page.wait_for_selector('[data-testid="fm-ctx-menu"]', timeout=5000)
            page.click('[data-testid="fm-ctx-properties"]')
            page.wait_for_selector('[data-testid="fm-props-calc-size"]', timeout=5000)
            size_before = (page.locator('[data-testid="fm-props-size"]').inner_text() or "").strip()
            check("folder Size starts as item count only", "2 items" in size_before, f"size={size_before!r}")
            page.click('[data-testid="fm-props-calc-size"]')
            # The button swaps to the computed value and removes itself.
            # wait_for_js polls via page.evaluate (CSP-safe; no unsafe-eval).
            try:
                wait_for_js(
                    page,
                    """() => {
                        const el = document.querySelector('[data-testid="fm-props-size"]');
                        return !!el && /350/.test(el.textContent) && /2 items/.test(el.textContent);
                    }""",
                    timeout=10000,
                )
                size_ok = True
            except AssertionError:
                size_ok = False
            size_after = (page.locator('[data-testid="fm-props-size"]').inner_text() or "").strip()
            check(
                "Calculate folder size shows 350 B · 2 items",
                size_ok and "350" in size_after and "2 items" in size_after,
                f"size={size_after!r}",
            )
            page.click(".fm-props-close")

            # ── AC3a: background context menu offers undo ──
            # Right-click the table header — inside .fm-content but not an item
            # row, so it routes to the background menu.
            page.locator("th.fm-col-owner").click(button="right")
            page.wait_for_selector('[data-testid="fm-bg-undo"]', timeout=5000)
            check("background menu offers Undo last move/rename", True)
            page.keyboard.press("Escape")

            # ── AC3b: cut → paste → Ctrl+Z round-trip through the real UI ──
            # Clicking a row focuses .fm-content (tabindex=0 ancestor), which is
            # what the document-level fmHandleKeyboard requires.
            page.locator('tr.fm-list-row[data-name="a.txt"]').click()
            page.keyboard.press("Control+x")
            goto_path(dest_dir)
            page.wait_for_timeout(800)  # let fmLoad of the empty dest/ settle
            page.locator(".fm-content").first.click(position={"x": 5, "y": 5})  # refocus inside the window
            page.keyboard.press("Control+v")
            check(
                "paste moved a.txt into dest/",
                wait_fs(lambda: os.path.exists(os.path.join(dest_dir, "a.txt")) and not os.path.exists(a_txt)),
            )
            page.keyboard.press("Control+z")
            check(
                "Ctrl+Z restored a.txt at its origin",
                wait_fs(lambda: os.path.exists(a_txt) and not os.path.exists(os.path.join(dest_dir, "a.txt"))),
            )

            check("no JS errors during the run", not errors, "; ".join(errors[:3]))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(fixture, ignore_errors=True)
        shutil.rmtree(DATA, ignore_errors=True)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("All Files UX checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
