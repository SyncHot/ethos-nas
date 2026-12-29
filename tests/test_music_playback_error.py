#!/usr/bin/env python3
"""Music playback failure feedback — the /music PWA must not fail silently (#378).

Regression guard: when the Music Engine package is missing (or down), the
stream proxy answers ``503`` with the ``ENGINE_MISSING`` detail. Tapping a
track used to end in silence — the mini player looked ready, nothing played
and no toast appeared. The UI must now show the backend's install
instruction and a visible error state instead of pretending to play.

The scenario mocks ``/api/music/stream`` as 503 in the browser (Playwright),
taps a search result and asserts the toast + player error state.

    .venv/bin/python tests/test_music_playback_error.py

Playwright is optional — the test skips (exit 0) when it is not installed.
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
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-music-playback-error-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "music-playback-error-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402
from backend.services import ytdlp_service  # noqa: E402
from ui_wait import wait_for_js  # noqa: E402

results: list[tuple[str, bool, str]] = []
BASE_URL = ""
TOKEN = ""


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1):
                return True
        except urllib.error.HTTPError:
            return True
        except Exception:  # noqa: BLE001 — still starting
            time.sleep(0.2)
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
    token = _create_token("music-err", "music-err", "admin")
    global BASE_URL, TOKEN
    BASE_URL, TOKEN = base, token

    state = {
        "liked": [],
        "playlists": [{"id": "pl1", "name": "Test", "tracks": []}],
        "history": [],
        "podcasts": {"subscribed": [], "episodes": {}},
        "radio": {"favorites": [], "recents": []},
    }

    def handler(route):
        request = route.request
        parsed = urllib.parse.urlparse(request.url)
        path = parsed.path
        method = request.method

        def reply(payload, status=200):
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))

        # The whole point of the scenario: the stream proxy answers 503 with
        # the ENGINE_MISSING install instruction (GET for <audio>, HEAD for
        # the UI's one-shot probe).
        if path == "/api/music/stream":
            reply({"detail": ytdlp_service.ENGINE_MISSING}, status=503)
            return
        if path == "/api/music/state" and method == "GET":
            reply(state)
            return
        if path == "/api/music/search/suggest":
            reply({"items": []})
            return
        if path == "/api/music/search":
            reply(
                {
                    "query": "test",
                    "tracks": {
                        "items": [
                            {
                                "id": "vid12345678",
                                "title": "Testowy utwór",
                                "artist": "Test Artysta",
                                "duration": 180,
                                "thumbnail": "",
                            },
                        ],
                        "total": 1,
                    },
                }
            )
            return
        if path.startswith("/api/music/"):
            reply({"ok": True})
            return
        route.continue_()

    try:
        if not wait_for(f"{base}/api/system/status"):
            print("server did not start")
            return 1

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.add_init_script(
                f"localStorage.setItem('token', {json.dumps(token)});"
                "localStorage.setItem('ethos.music.offline.mirrorAck', '1');"
            )
            page.route("**/api/music/**", handler)
            page.goto(f"{base}/music", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=10000)

            # Search → one mocked result → tap it (the engine-less stream).
            page.click('[data-testid="music-nav-search"]')
            wait_for_js(page, "document.getElementById('mu-search-input') !== null", timeout=8000)
            page.fill("#mu-search-input", "test")
            page.press("#mu-search-input", "Enter")
            page.wait_for_selector("#mu-results .mu-row-title", timeout=8000)
            page.locator(".mu-row[data-key]").first.click()

            # The player opens with the track — then the stream fails (the
            # engine retries once, then the UI probes and reports).
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=5000)

            toast_text = ""
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    toast_text = page.inner_text("#toastContainer")
                except Exception:  # noqa: BLE001 — container may not exist yet
                    toast_text = ""
                if "Music Engine" in toast_text:
                    break
                page.wait_for_timeout(250)
            check(
                "a failed stream shows a toast with the Music Engine install instruction",
                "Music Engine" in toast_text and "Packages" in toast_text,
                f"toast={toast_text[:200]!r}",
            )

            # The player must show an error state instead of "Playing".
            # The label is uppercased by CSS (text-transform), so compare loosely.
            label = page.inner_text("#mu-player-label").strip()
            check(
                "the full player no longer claims 'Playing' after a failure",
                label.lower() == "playback failed",
                f"label={label!r}",
            )
            label_error = page.evaluate(
                "() => document.getElementById('mu-player-label').classList.contains('mu-error')"
            )
            mini_error = page.evaluate("() => document.getElementById('mu-mini').classList.contains('mu-error')")
            check("the player label carries the error styling", bool(label_error))
            check("the mini player carries the error styling", bool(mini_error))

            # A new track clears the stale error state (#378).
            cleared = page.evaluate(
                """async () => {
                    const { engine } = await import('/static/music/player.js');
                    engine.playQueue([{ id: 'vidother0001', title: 'Drugi', artist: 'Test' }], 0);
                    await new Promise((resolve) => setTimeout(resolve, 300));
                    const { ui } = await import('/static/music/state.js');
                    return ui.playError === null;
                }"""
            )
            check("selecting another track clears the playback error state", bool(cleared))

            # #389: the failure must leave a trace in the Log Viewer — the PWA
            # reports it through core/logger.js as a browser:music error entry.
            log_entry = None
            deadline = time.time() + 20
            while time.time() < deadline and not log_entry:
                try:
                    req = urllib.request.Request(
                        f"{base}/api/logs?limit=100",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        entries = (json.loads(resp.read().decode()) or {}).get("entries") or []
                    log_entry = next(
                        (
                            entry
                            for entry in entries
                            if entry.get("source") == "browser:music"
                            and entry.get("message") == "Music playback failed"
                        ),
                        None,
                    )
                except Exception:  # noqa: BLE001 — server still flushing
                    pass
                if not log_entry:
                    page.wait_for_timeout(500)
            check(
                "the failure is logged as a browser:music error entry",
                bool(log_entry),
                "no 'Music playback failed' entry in /api/logs",
            )
            if log_entry:
                detail = str(log_entry.get("detail") or "")
                check(
                    "the log entry carries track context and no token",
                    "vid12345678" in detail and "token=" not in detail,
                    f"detail={detail[:200]!r}",
                )

            check("no uncaught page errors", not errors, "; ".join(errors))
            browser.close()

        return 1 if any(not ok for _name, ok, _detail in results) else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)
        failed = [r for r in results if not r[1]]
        print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")


if __name__ == "__main__":
    sys.exit(main())
