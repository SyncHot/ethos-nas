"""FM ZIP download + archive extraction through the real UI (#243 guard).

Drives the File Manager with Playwright against an isolated instance:
  * the file context menu offers "Extract Here" / "Extract to…" for archives,
  * "Extract here" unpacks next to the archive (folder named after it),
  * the "Extract to…" dialog (destination / folder name / password / overwrite)
    extracts into the chosen destination,
  * the toolbar ZIP button opens /api/files/zip with the selected paths and the
    response is a real ZIP body,
  * no JS console errors during the run.

The zip/extract slice lives in frontend/static/apps/files/archive.js since
#243 — this test is its UI regression guard (static ext-list guards stay in
tests/test_archive_extract.py).
"""

from __future__ import annotations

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
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-files-archive-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "files-archive-ui-test",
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
    """Bounded poll for a filesystem state (extraction runs in a worker)."""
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
    fixture = tempfile.mkdtemp(prefix="ethos-fm-archive-")
    data_dir = os.path.join(fixture, "data")
    dest_dir = os.path.join(fixture, "dest")
    os.makedirs(data_dir)
    os.makedirs(dest_dir)
    zip_path = os.path.join(data_dir, "sample.zip")
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("hello.txt", "archive-inside")
    with open(os.path.join(data_dir, "plain.txt"), "w") as fh:
        fh.write("plain")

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

            goto_path(data_dir)
            page.wait_for_selector('[data-name="sample.zip"]', timeout=10000)
            # List view gives deterministic row selectors (same as test_files_ux_ui).
            page.click('[data-testid="fm-view-list"]')
            page.wait_for_selector("tr.fm-list-row[data-name='sample.zip']", timeout=5000)

            zip_row = "tr.fm-list-row[data-name='sample.zip']"

            # ── Context menu offers both extract actions for an archive ──
            page.locator(zip_row).click(button="right")
            page.wait_for_selector('[data-testid="fm-ctx-menu"]', timeout=5000)
            check("context menu offers Extract Here", page.locator('[data-testid="fm-ctx-extract"]').count() >= 1)
            check(
                "context menu offers Extract to…",
                page.locator('[data-testid="fm-ctx-extract-to"]').count() >= 1,
            )
            page.keyboard.press("Escape")

            # ── Extract here → folder named after the archive next to it ──
            page.locator(zip_row).click(button="right")
            page.wait_for_selector('[data-testid="fm-ctx-extract"]', timeout=5000)
            page.click('[data-testid="fm-ctx-extract"]')
            here_ok = wait_fs(lambda: os.path.exists(os.path.join(data_dir, "sample", "hello.txt")))
            check("Extract Here unpacks into sample/", here_ok)
            if here_ok:
                with open(os.path.join(data_dir, "sample", "hello.txt"), encoding="utf-8") as fh:
                    check("extracted content matches the archive", fh.read() == "archive-inside")
            # Remove it so the dialog run below proves a fresh extraction.
            shutil.rmtree(os.path.join(data_dir, "sample"), ignore_errors=True)

            # ── Extract to… dialog → chosen destination ──
            page.locator(zip_row).click(button="right")
            page.wait_for_selector('[data-testid="fm-ctx-extract-to"]', timeout=5000)
            page.click('[data-testid="fm-ctx-extract-to"]')
            dest_input = page.locator('[data-testid="fm-extract-dest"]')
            dest_input.wait_for(timeout=5000)
            sub_input = page.locator('[data-testid="fm-extract-subfolder"]')
            check("dialog pre-fills the archive folder name", sub_input.input_value() == "sample")
            check(
                "dialog has password + overwrite controls",
                page.locator('[data-testid="fm-extract-password"]').count() == 1
                and page.locator('[data-testid="fm-extract-overwrite"]').count() == 1,
            )
            dest_input.fill(dest_dir)
            sub_input.fill("")  # empty → straight into the destination folder
            page.click('[data-testid="modal-form-ok"]')
            dialog_ok = wait_fs(lambda: os.path.exists(os.path.join(dest_dir, "hello.txt")))
            check("Extract to… unpacks into the chosen destination", dialog_ok)

            # ── Toolbar ZIP button → real ZIP body for the selection ──
            page.locator(zip_row).click()  # select the archive row
            zip_btn = page.locator('[data-testid="fm-zip-btn"]')
            wait_for_js(
                page,
                """() => { const b = document.querySelector('[data-testid="fm-zip-btn"]');
                      return !!b && !b.disabled; }""",
                timeout=5000,
            )
            # The endpoint answers with Content-Disposition: attachment, so the
            # popup tab never commits a navigable URL — capture the exact URL
            # fmZipSelected passes to window.open instead.
            page.evaluate("""() => {
                window.__lastZipUrl = null;
                const orig = window.open;
                window.open = function (url, ...rest) {
                    window.__lastZipUrl = String(url || '');
                    return orig.call(window, url, ...rest);
                };
            }""")
            zip_btn.click()
            wait_for_js(
                page,
                "() => typeof window.__lastZipUrl === 'string' && window.__lastZipUrl.indexOf('/api/files/zip') !== -1",
                timeout=15000,
            )
            url = page.evaluate("window.__lastZipUrl")
            check(
                "ZIP button opens /api/files/zip with the selection",
                "/api/files/zip?path=" in url,
                f"url={url[:120]!r}",
            )
            resp = page.request.get(base + url if url.startswith("/") else url)
            body = resp.body()
            check(
                "ZIP download returns a real archive",
                resp.ok and body[:2] == b"PK",
                f"status={resp.status} magic={body[:2]!r}",
            )
            for extra in context.pages:
                if extra is not page:
                    extra.close()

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
    print("All Files archive UI checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
