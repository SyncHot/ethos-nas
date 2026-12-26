#!/usr/bin/env python3
"""Folder upload (#510) — real-UI smoke for the Files app folder picker.

Boots an isolated EthOS instance, opens Files and drives the real UI:

  • the toolbar ships an "Upload folder" button + webkitdirectory input (AC1),
  • selecting a directory queues every file with its relative path and the
    nested tree is recreated in the destination (AC1),
  • the shared progress panel shows one row per file, titled with the relative
    path, and the row settles as done (AC2 — no dedicated upload UI).

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_folder_upload_ui.py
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

DATA = tempfile.mkdtemp(prefix="ethos-folder-upload-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "folder-upload-ui-test",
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


def wait_fs(predicate, timeout_s: float = 25.0) -> bool:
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

    fixture = tempfile.mkdtemp(prefix="ethos-folder-upload-fixture-")
    dest_dir = os.path.join(fixture, "dest")
    # Source tree the picker will select — webkitRelativePath becomes
    # "Holiday/..." exactly like a real folder selection.
    src_dir = os.path.join(fixture, "Holiday")
    os.makedirs(os.path.join(src_dir, "2024"))
    with open(os.path.join(src_dir, "2024", "beach.txt"), "wb") as fh:
        fh.write(b"beach-day")
    with open(os.path.join(src_dir, "notes.txt"), "wb") as fh:
        fh.write(b"trip-notes")
    os.makedirs(os.path.join(DATA, "logs"), exist_ok=True)
    os.makedirs(dest_dir)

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

            # Navigate to the destination directory through the real pathbar.
            page.click('[data-testid="fm-path-edit"]')
            inp = page.locator(".fm-path-input")
            inp.wait_for(timeout=5000)
            inp.fill(dest_dir)
            inp.press("Enter")
            page.wait_for_selector(".fm-content", timeout=10000)

            # AC1: the toolbar ships the folder-upload control.
            check("Upload folder button present", page.locator('[data-testid="fm-upload-folder-btn"]').count() == 1)
            folder_input = page.locator("input.fm-folder-input[webkitdirectory]")
            check("webkitdirectory input present", folder_input.count() == 1)

            # AC1: pick a directory — Chromium fills webkitRelativePath from
            # the selected tree ("Holiday/2024/beach.txt", ...).
            folder_input.first.set_input_files(src_dir)

            # AC2: one shared progress row per file, titled with the relative path.
            rows = page.locator('[data-testid="upload-item"]')
            rows.first.wait_for(timeout=10000)
            check("progress rows queued", rows.count() >= 2, f"count={rows.count()}")
            titles = [rows.nth(i).locator(".task-progress-name").inner_text() or "" for i in range(rows.count())]
            check(
                "row titled with relative path",
                any("Holiday/2024/beach.txt" in t for t in titles),
                str(titles),
            )

            # AC1: the nested tree is recreated under the destination.
            beach = os.path.join(dest_dir, "Holiday", "2024", "beach.txt")
            notes = os.path.join(dest_dir, "Holiday", "notes.txt")
            check("nested file landed", wait_fs(lambda: os.path.isfile(beach)), beach)
            check("sibling file landed", wait_fs(lambda: os.path.isfile(notes)), notes)
            if os.path.isfile(beach):
                with open(beach, "rb") as fh:
                    check("content intact", fh.read() == b"beach-day")

            # AC2: rows settle (done) — the shared panel, no dedicated UI.
            end = time.time() + 15
            settled = False
            while time.time() < end:
                states = page.evaluate(
                    "() => [...document.querySelectorAll('[data-testid=\"upload-item\"]')].map(r => r.className)"
                )
                if states and all("is-done" in c for c in states):
                    settled = True
                    break
                time.sleep(0.3)
            check("progress rows settle as done", settled, str(states) if states else "no rows")

            check("no page errors", not errors, "; ".join(errors[:3]))
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
