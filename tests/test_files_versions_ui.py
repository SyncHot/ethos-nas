#!/usr/bin/env python3
"""File version history (#452) — real-UI smoke for the Files "Version history" dialog.

Boots an isolated EthOS instance, plants one folder backup schedule with a
hand-made snapshot generation for a file in the home directory, opens Files
and drives the real UI:

  • right-click on the file offers "Version history…",
  • the dialog lists the stored snapshot generation,
  • Restore (with confirm) copies the version back next to the current file
    and the new copy appears in the listing.

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_files_versions_ui.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-files-versions-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "files-versions-ui-test",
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
    import urllib.error
    import urllib.request

    end = time.time() + 45
    while time.time() < end:
        try:
            with urllib.request.urlopen(base + "/api/system/status", timeout=2) as resp:
                if resp.status in (200, 401):
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    import getpass

    home = Path.home()
    if not str(home).startswith("/home/"):
        print(f"  [FAIL] this test needs a writable /home (got {home})")
        return 1

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = Path(DATA) / "server.log"
    log = open(log_path, "w")
    env = {**os.environ, "ETHOS_PORT": str(port)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    tag = f"{getpass.getuser()}-{os.getpid()}"
    fixture = home / f"ethos-versions-ui-{tag}"
    fixture.mkdir(parents=True, exist_ok=True)
    (fixture / "doc.txt").write_text("current v2\n", encoding="utf-8")

    # Plant one folder schedule + a snapshot generation (Backup Manager v2 layout).
    generation = "2026-01-02T03-04-05"
    snap_data = Path(DATA) / "bkpt" / fixture.name / "snapshots" / generation / "data"
    snap_data.mkdir(parents=True, exist_ok=True)
    (snap_data / "doc.txt").write_text("old v1\n", encoding="utf-8")
    schedule = {
        "id": "versched-ui",
        "name": "versions-ui-test",
        "type": "folder",
        "enabled": True,
        "cron": "0 2 * * *",
        "source": str(fixture),
        "destination": str(Path(DATA) / "bkpt"),
    }
    (Path(DATA) / "backup_schedules.json").write_text(
        json.dumps({"version": 2, "schedules": [schedule]}), encoding="utf-8"
    )

    token = _create_token("admin", "admin", "admin")
    try:
        if not wait_ready(base):
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            check("isolated instance ready", False)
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

            # Navigate to the fixture folder through the real pathbar.
            page.click('[data-testid="fm-path-edit"]')
            inp = page.locator(".fm-path-input")
            inp.wait_for(timeout=5000)
            inp.fill(str(fixture))
            inp.press("Enter")
            page.wait_for_selector('[data-name="doc.txt"]', timeout=10000)

            # List view gives stable tr.fm-list-row anchors for right-click.
            page.click('[data-testid="fm-view-list"]')
            row = page.locator('tr.fm-list-row[data-name="doc.txt"]')
            row.wait_for(timeout=5000)

            # Right-click the file → the item menu must offer Version history.
            row.click(button="right")
            menu_item = page.locator('[data-testid="fm-ctx-versions"]')
            menu_item.wait_for(timeout=5000)
            check("context menu offers Version history", menu_item.count() == 1)
            menu_item.click()

            # The dialog lists the planted generation.
            title = page.locator('[data-testid="ethos-modal-title"]')
            title.wait_for(timeout=5000)
            check("version dialog opens for the file", "Version history" in (title.text_content() or ""))
            row = page.locator('[data-testid="fm-versions-row"]')
            row.wait_for(timeout=5000)
            check(
                "stored generation listed",
                row.count() == 1 and row.first.get_attribute("data-generation") == generation,
                f"rows={row.count()}",
            )

            # Restore → confirm → the suffixed copy lands next to the current file.
            page.locator('[data-testid="fm-versions-restore"]').first.click()
            ok_btn = page.locator('[data-testid="ethos-modal-ok"]')
            ok_btn.wait_for(timeout=5000)
            ok_btn.click()  # confirm dialog
            page.wait_for_timeout(1500)  # restore + broadcast + refresh round-trip

            # Close the version dialog, then verify the restored copy in the listing.
            close_btn = page.locator('[data-testid="ethos-modal-close"]')
            if close_btn.count():
                close_btn.first.click()
            page.wait_for_timeout(800)
            expected_name = f"doc.{generation}.txt"
            restored_row = page.locator(f'[data-name="{expected_name}"]')
            check("restored version appears in the listing", restored_row.count() >= 1, f"expected row {expected_name}")
            check("no JS page errors", not errors, "; ".join(errors[:3]))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        shutil.rmtree(fixture, ignore_errors=True)
        shutil.rmtree(DATA, ignore_errors=True)

    print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
