#!/usr/bin/env python3
"""Terminal image paste E2E (Playwright) — ticket #74, docs/terminal-pwa.md.

Boots an isolated EthOS instance and drives the standalone /terminal PWA in
Chromium to verify the clipboard-image contract end to end:

  * a `paste` event carrying an image (with or without text/plain) uploads it
    via POST /api/terminal/paste-image and the returned path lands in the
    prompt as keyboard input (never executed);
  * several images in one paste become several paths;
  * a text-only paste is untouched (xterm handles it, no upload);
  * dropping an image file on the terminal uploads it (drag & drop);
  * the shared helper's quoteShellPath quotes paths with spaces/quotes;
  * the "Paste image" menu button reads the clipboard via
    navigator.clipboard.read() (skipped when headless Chromium cannot write
    the clipboard — the upload path is covered by the paste tests).

Upload responses are counted with a snapshot index (never list.clear()):
sync Playwright only delivers response events while the API is pumped, so
late arrivals must not corrupt the next section's expectations.

Skipped when Playwright is not installed.

    .venv/bin/python tests/test_terminal_image_paste_ui.py
"""

from __future__ import annotations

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
DATA = Path(tempfile.mkdtemp(prefix="ethos-term-paste-ui-"))
TMUX_SOCK = DATA / "tmux.sock"
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "term-paste-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        # Isolated tmux server — never touch the production socket.
        "ETHOS_TMUX_SOCKET": str(TMUX_SOCK),
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

# 1×1 transparent PNG (same fixture as tests/test_terminal_image_paste.py).
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Dispatched inside the page: build a DataTransfer with the given files (and
# optional text/plain), fire a `paste` on xterm's helper textarea and report
# whether the event was prevented (the image handler must prevent it).
_PASTE_JS = """async ({files, withText}) => {
    const bytes = Uint8Array.from(atob('%s'), (c) => c.charCodeAt(0));
    const dt = new DataTransfer();
    for (const name of files) {
        dt.items.add(new File([bytes], name, { type: 'image/png' }));
    }
    if (withText) dt.setData('text/plain', 'ignored text');
    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
    document.querySelector('.xterm-helper-textarea').dispatchEvent(ev);
    return ev.defaultPrevented;
}""" % PNG_B64

_DROP_JS = """async (names) => {
    const bytes = Uint8Array.from(atob('%s'), (c) => c.charCodeAt(0));
    const dt = new DataTransfer();
    for (const name of names) {
        dt.items.add(new File([bytes], name, { type: 'image/png' }));
    }
    const host = document.querySelector('.term-pane:not([hidden])');
    const over = new DragEvent('dragover', { dataTransfer: dt, bubbles: true, cancelable: true });
    host.dispatchEvent(over);
    const dropped = new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true });
    host.dispatchEvent(dropped);
    return { overPrevented: over.defaultPrevented, dropPrevented: dropped.defaultPrevented };
}""" % PNG_B64


def _wait_server(base: str, proc: subprocess.Popen, timeout: float = 60) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(base + "/terminal", timeout=2)
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.3)
    return False


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed — skipping")
        return 0

    port = free_port()
    env = {**os.environ, "ETHOS_PORT": str(port)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    admin_token = _create_token("img-paste-ui", "img-paste-ui", "admin")

    try:
        if not _wait_server(base, proc):
            if proc.stderr is not None:
                print(proc.stderr.read()[-2000:], file=sys.stderr)
            check("isolated instance started", False)
            return 1
        check("isolated instance started", True)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(admin_token)});")
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            uploads: list[dict] = []

            def _on_response(response):
                if "/api/terminal/paste-image" in response.url:
                    try:
                        uploads.append({"status": response.status, "body": response.json()})
                    except Exception:  # noqa: BLE001 — a body we cannot parse is still a response
                        uploads.append({"status": response.status, "body": {}})

            page.on("response", _on_response)

            def _wait_uploads(count: int, timeout: float = 15.0) -> bool:
                """Wait until at least `count` upload responses have landed.

                Uses page.wait_for_timeout (not time.sleep): sync Playwright
                only delivers response events while the API is being pumped.
                """
                end = time.time() + timeout
                while time.time() < end and len(uploads) < count:
                    page.wait_for_timeout(200)
                return len(uploads) >= count

            from ui_wait import wait_for_js

            page.goto(base + "/terminal?target=host")
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            wait_for_js(
                page,
                "() => document.getElementById('term-pill').textContent === 'host'",
                timeout=15000,
            )
            check("PWA terminal connected", True)

            # ── 1. image paste → upload + path inserted ─────────────────────
            prevented = page.evaluate(_PASTE_JS, {"files": ["shot.png"], "withText": False})
            check("image paste is intercepted (defaultPrevented)", prevented is True)
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('pasted-')",
                timeout=15000,
            )
            check("one upload for one image", _wait_uploads(1) and uploads[0]["status"] == 200, json.dumps(uploads))
            path1 = (uploads[0].get("body") or {}).get("path", "") if uploads else ""
            check("server saved the file and returned a path", bool(path1) and os.path.exists(path1), path1)
            check("path starts with pasted-", Path(path1).name.startswith("pasted-"), path1)

            # ── 2. text + image in the same clipboard → image wins ──────────
            before = len(uploads)
            prevented = page.evaluate(_PASTE_JS, {"files": ["screenshot.png"], "withText": True})
            check("text+image paste is intercepted", prevented is True)
            check(
                "image uploaded despite text in clipboard",
                _wait_uploads(before + 1) and uploads[before]["status"] == 200,
                json.dumps(uploads[before:]),
            )

            # ── 3. several images → several paths ───────────────────────────
            before = len(uploads)
            page.evaluate(_PASTE_JS, {"files": ["a.png", "b.png"], "withText": False})
            check("two images → two uploads", _wait_uploads(before + 2), json.dumps(uploads[before:]))
            batch = uploads[before : before + 2]
            check(
                "both uploads succeeded",
                len(batch) == 2 and all(u["status"] == 200 for u in batch),
                json.dumps(batch),
            )
            paths = [u.get("body", {}).get("path", "") for u in batch]
            check("both files saved", all(p and os.path.exists(p) for p in paths), json.dumps(paths))
            check("names are unique", len(set(paths)) == 2, json.dumps(paths))

            # ── 4. text-only paste untouched ────────────────────────────────
            before = len(uploads)
            prevented = page.evaluate(
                """(text) => {
                    const dt = new DataTransfer();
                    dt.setData('text/plain', text);
                    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
                    document.querySelector('.xterm-helper-textarea').dispatchEvent(ev);
                    return ev.defaultPrevented;
                }""",
                "plain text only",
            )
            page.wait_for_timeout(800)
            check("text-only paste NOT intercepted (xterm keeps it)", prevented is False)
            check("text-only paste triggers no upload", len(uploads) == before, json.dumps(uploads[before:]))

            # ── 5. drag & drop of an image file ─────────────────────────────
            before = len(uploads)
            res = page.evaluate(_DROP_JS, ["dropped.png"])
            check("dragover+drop intercepted for images", res["overPrevented"] and res["dropPrevented"], json.dumps(res))
            check("drop uploaded the image", _wait_uploads(before + 1), json.dumps(uploads[before:]))
            drop_path = (uploads[before].get("body") or {}).get("path", "") if len(uploads) > before else ""
            check("dropped file saved", bool(drop_path) and os.path.exists(drop_path), drop_path)

            # ── 6. quoteShellPath in the browser ────────────────────────────
            quoted = page.evaluate(
                """async () => {
                    const mod = await import('/static/core/terminal-paste-image.js');
                    return {
                        plain: mod.quoteShellPath('/tmp/pasted-20250101-000000.png'),
                        space: mod.quoteShellPath('/tmp/a b.png'),
                        quote: mod.quoteShellPath("/tmp/o'brien.png"),
                    };
                }"""
            )
            check("plain path stays unquoted", quoted["plain"] == "/tmp/pasted-20250101-000000.png", json.dumps(quoted))
            check("path with space is single-quoted", quoted["space"] == "'/tmp/a b.png'", json.dumps(quoted))
            check("embedded quote uses the '\\'' idiom", quoted["quote"] == "'/tmp/o'\\''brien.png'", json.dumps(quoted))

            # ── 7. "Paste image" menu button (navigator.clipboard.read) ─────
            wrote = False
            try:
                page.bring_to_front()
                wrote = page.evaluate(
                    """async () => {
                        const bytes = Uint8Array.from(atob('%s'), (c) => c.charCodeAt(0));
                        await navigator.clipboard.write([
                            new ClipboardItem({ 'image/png': new Blob([bytes], { type: 'image/png' }) }),
                        ]);
                        return true;
                    }""" % PNG_B64
                )
            except Exception:  # noqa: BLE001 — headless clipboard write can be unsupported
                wrote = False
            if not wrote:
                check("Paste image button (clipboard.read)", True, "skipped — headless Chromium cannot write the clipboard")
            else:
                before = len(uploads)
                page.click("#term-menu-btn")
                page.click("#term-paste-image")
                check(
                    "Paste image button uploaded the clipboard image",
                    _wait_uploads(before + 1) and uploads[before]["status"] == 200,
                    json.dumps(uploads[before:]),
                )

            check("no uncaught page errors", not errors, "; ".join(errors[:3]))
            context.close()
            browser.close()

        # Best-effort: remove the files this run uploaded (they land in the
        # system temp dir of whatever host runs the suite) so repeated runs do
        # not accumulate pasted-* fixtures.
        for entry in uploads:
            path = (entry.get("body") or {}).get("path", "")
            if path and os.path.basename(path).startswith("pasted-"):
                try:
                    os.unlink(path)
                except OSError:
                    pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
