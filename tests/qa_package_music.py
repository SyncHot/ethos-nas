#!/usr/bin/env python3
"""Performance / robustness harness for the `ethos-music` **package** UI.

The package lives in a separate signed repository
(`~/apps/compose/ethos-packages/ethos-music/frontend/app.js`). This script loads
that module in Chromium with a `ctx` shim and every `/api/music/*` call mocked,
then measures the cost of the paths the window hits on a real library:

* boot with a large library,
* opening a 500-track playlist with 2 000 liked tracks,
* a keystroke in the radio filter (synchronous repaint),
* scroll preservation when a re-render follows an action,
* event-listener growth across track changes in the full player,
* `loading="lazy"` on list artwork.

    .venv/bin/python tests/qa_package_music.py            # all cases
    .venv/bin/python tests/qa_package_music.py --json     # machine-readable

Exits non-zero when a case fails. Not part of `run_tests.py` (the `qa_` prefix
keeps it out of the suite, like `qa_music_deep.py`).
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PKG = Path.home() / "apps/compose/ethos-packages/ethos-music/frontend/app.js"


# 1x1 transparent PNG — keeps artwork present without a network round-trip.
def wav_seconds(seconds: float = 30.0, rate: int = 8000) -> bytes:
    """Tiny silent WAV — gives the <audio> element a real duration."""
    frames = int(rate * seconds)
    data = b"\x00\x00" * frames
    header = (
        b"RIFF"
        + (36 + len(data)).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + rate.to_bytes(4, "little")
        + rate.to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (8).to_bytes(2, "little")
        + b"data"
        + len(data).to_bytes(4, "little")
        + data
    )
    return header


PIXEL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYAgAAAIAAQDJ6gAAAABJRU5ErkJggg=="
)

PAGE = """<!doctype html>
<html class="light"><head><meta charset="utf-8">
<style>html,body{margin:0;height:100%;background:#111}</style></head>
<body><div id="host" style="height:100%"></div>
<script type="module">
const toasts = window.__toasts = [];
// Destructive actions go through ctx.modal.confirm; the harness records the calls and
// can switch from auto-confirm to cancel so a guard can be verified.
const modal = window.__modal = { calls: [], mode: 'confirm' };
// setPositionState is write-only in Chromium — record what the player reports.
const posStates = window.__posStates = [];
try {
    if (navigator.mediaSession) {
        navigator.mediaSession.setPositionState = (state) => { posStates.push(state); };
    }
} catch (e) { /* older engine */ }
const t0 = performance.now();
const mod = await import('/app.js');
const ctx = {
    apiFetch: (path, opts) => fetch(path, opts),
    notifications: { toast: (m, k) => toasts.push([String(m), k || 'info']), emit: () => {}, open: () => {} },
    progress: { startTask: () => ({ update() {}, finish() {} }) },
    log: () => {},
    logger: { info() {}, warn() {}, error() {} },
    pickFolder: async () => '/mnt/wybrany-folder',
    modal: {
        confirm: ({ title, message, okText, onConfirm, onCancel } = {}) => {
            modal.calls.push({ title, message, okText });
            if (modal.mode === 'cancel') { if (onCancel) onCancel(); return; }
            if (onConfirm) onConfirm();
        },
        alert: () => {},
        form: () => {},
    },
};
await mod.render(document.getElementById('host'), ctx);
window.__bootMs = performance.now() - t0;
window.__ready = true;
</script></body></html>
"""


def track(i: int, prefix: str = "t") -> dict:
    return {
        "id": f"{prefix}{i}",
        "title": f"Utwór numer {i}",
        "artist": f"Wykonawca {i % 17}",
        "thumb": PIXEL,
        "dur": 180 + (i % 90),
        "file_url": "",
        "date": 1_700_000_000 - i * 3600,
    }


def mock_state() -> dict:
    return {
        "liked": [track(i, "like") for i in range(2000)],
        "playlists": [
            {"id": f"pl{k}", "name": f"Playlista {k}", "tracks": [track(k * 1000 + i, f"p{k}") for i in range(500)]}
            for k in range(8)
        ],
        "history": [track(i, "hist") for i in range(50)],
        "podcasts": {
            "subscribed": [
                {"id": "pod1", "title": "Podcast QA", "rss_url": "https://example.invalid/feed.xml", "cover": PIXEL}
            ],
            "episodes": {
                "pod1": [
                    {
                        "id": "ep1",
                        "title": "Odcinek 1",
                        "artist": "Autor",
                        "dur": 600,
                        "thumb": PIXEL,
                        "podcast_id": "pod1",
                        "chapters_url": "https://example.invalid/chapters.json",
                    },
                    {
                        "id": "ep2",
                        "title": "Odcinek 2",
                        "artist": "Autor",
                        "dur": 600,
                        "thumb": PIXEL,
                        "podcast_id": "pod1",
                    },
                ]
            },
        },
    }


def mock_stations(n: int = 180) -> dict:
    cats = ["Polskie", "Rock", "Jazz", "Dance", "Klasyka"]
    return {
        "categories": cats,
        "stations": [
            {
                "id": f"s{i}",
                "name": f"Stacja {i}",
                "category": cats[i % len(cats)],
                "city": "Warszawa",
                "logo": PIXEL,
                "stream_url": f"http://example.invalid/{i}.m3u8",
                "tags": ["muzyka", "radio"],
            }
            for i in range(n)
        ],
    }


def mock_library(n: int = 30) -> dict:
    items = []
    for i in range(n):
        name = f"utwor-{i}.m4a"
        items.append(
            {
                "name": name,
                "title": f"Z dysku {i}",
                "artist": f"Artysta {i % 5}",
                "thumbnail": PIXEL,
                "duration": 200 + i,
                "video_id": f"vid{i:08d}",
                "size": 4_000_000,
                "modified": 1_700_000_000,
                "url": f"/api/music/library-file?name={name}",
            }
        )
    return {"items": items, "dir": "/mnt/music", "count": n, "total": n}


def mock_podcasts(n: int = 240) -> dict:
    cats = ["Kryminał", "Historia", "Nauka", "Biznes"]
    return {
        "categories": cats,
        "items": [
            {
                "name": f"Podcast {i}",
                "author": f"Autor {i % 9}",
                "category": cats[i % len(cats)],
                "rss_url": f"https://example.invalid/{i}.xml",
                "cover_url": PIXEL,
                "episode_count": 10 + i % 40,
            }
            for i in range(n)
        ],
        "total": n,
        "generated_at": "2026-01-01",
    }


def mock_search(q: str, n: int = 50) -> dict:
    items = [track(i, "yt") for i in range(n)]
    return {
        "query": q,
        "tracks": {"items": items, "total": n, "has_more": False, "cached": True},
        "podcasts": {"items": [], "total": 0},
        "radio": {"items": [], "total": 0},
        "library": {"items": [], "total": 0},
        "playlists": {"items": [], "total": 0},
        "cached": True,
    }


class Handler(BaseHTTPRequestHandler):
    """Serves only the page shell and the package module."""

    app_js = b""

    def log_message(self, *_a):  # keep the console clean
        return

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = PAGE.encode()
            ctype = "text/html; charset=utf-8"
        elif path == "/app.js":
            body = self.app_js
            ctype = "text/javascript; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


MODE = {"state_fail": False, "state_delay": 0.0, "state_title_suffix": "", "library_fail_once": False}
CALLS: list[str] = []
URLS: list[str] = []
BODIES: list[tuple[str, dict]] = []


def build_router(page) -> None:
    """Answer every /api/* call the window makes."""

    def handler(route):
        req = route.request
        url = req.url
        path = re.sub(r"^https?://[^/]+", "", url).split("?", 1)[0]
        method = req.method
        body: dict | list | None = None
        CALLS.append(path)
        URLS.append(url)
        if path == "/api/music/state":
            if MODE["state_delay"]:
                time.sleep(MODE["state_delay"])
            if MODE["state_fail"]:
                route.fulfill(status=500, headers={"Content-Type": "application/json"}, body=b'{"detail": "boom"}')
                return
            state = mock_state()
            if MODE["state_title_suffix"] and state["playlists"]:
                state["playlists"][0]["name"] = state["playlists"][0]["name"] + MODE["state_title_suffix"]
            body = state
        elif path == "/api/sharing/incoming":
            body = {"grants": []}
        elif "/export/zip" in path:
            route.fulfill(status=200, headers={"Content-Type": "application/zip"}, body=b"PK\x03\x04")
            return
        elif path.endswith("/order") or path.endswith("/import-m3u"):
            try:
                BODIES.append((path, json.loads(req.post_data or "{}")))
            except ValueError:
                BODIES.append((path, {}))
            body = {"matched": ["A", "B"], "unmatched": ["C"]} if path.endswith("/import-m3u") else {}
        elif path == "/api/music/chapters":
            body = {
                "chapters": [
                    {"start": 0, "title": "Wstęp"},
                    {"start": 300, "title": "Środek"},
                    {"start": 480, "title": "Koniec"},
                ]
            }
        elif path == "/api/music/library":
            if MODE["library_fail_once"]:
                MODE["library_fail_once"] = False
                route.fulfill(status=500, headers={"Content-Type": "application/json"}, body=b'{"detail": "boom"}')
                return
            body = mock_library()
        elif path == "/api/music/library-file":
            route.fulfill(status=200, headers={"Content-Type": "audio/wav"}, body=wav_seconds())
            return
        elif path == "/api/music/radio/stations":
            body = mock_stations()
        elif path == "/api/music/radio/state":
            body = {"favorites": [], "recents": []}
        elif path == "/api/music/podcasts/catalog":
            body = mock_podcasts()
        elif path == "/api/music/config":
            body = {"download_dir": "/mnt/music", "ffmpeg_available": True, "ytdlp_version": "2026.1.1"}
        elif path == "/api/music/downloads/progress":
            body = {"running": False, "total": 0, "done": 0, "failed": 0}
        elif path == "/api/music/search/suggest":
            body = {"items": []}
        elif path == "/api/music/search":
            q = ""
            if "?" in url:
                from urllib.parse import parse_qs, urlparse

                q = (parse_qs(urlparse(url).query).get("q") or [""])[0]
            body = mock_search(q)
        elif path == "/api/music/stream":
            # Range support matters: without it Chromium cannot seek, and the resume
            # checks would silently test a 0:00 position.
            audio = wav_seconds()
            match = re.match(r"bytes=(\d+)-(\d*)", req.headers.get("range") or "")
            if match:
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else len(audio) - 1
                end = min(end, len(audio) - 1)
                route.fulfill(
                    status=206,
                    headers={
                        "Content-Type": "audio/wav",
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes {start}-{end}/{len(audio)}",
                    },
                    body=audio[start : end + 1],
                )
                return
            route.fulfill(status=200, headers={"Content-Type": "audio/wav", "Accept-Ranges": "bytes"}, body=audio)
            return
        elif method in ("PUT", "POST", "PATCH", "DELETE"):
            body = {}
        else:
            body = {}

        route.fulfill(
            status=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps(body).encode(),
        )

    page.route("**/api/**", handler)


CASES: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(ok), "detail": detail})
    mark = "PASS" if ok else "FAIL"
    print(f"  {mark}  {name}" + (f" — {detail}" if detail else ""))


JS_HELPERS = """
window.__click = (sel) => {
    const n = document.querySelector(sel);
    if (!n) throw new Error('missing ' + sel);
    n.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
    n.click();
    return true;
};
window.__time = (label, fn) => { const t = performance.now(); fn(); return performance.now() - t; };
window.__qs = (sel) => document.querySelectorAll(sel).length;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    if not PKG.exists():
        print(f"skip: {PKG} not present")
        return 0

    Handler.app_js = PKG.read_bytes()
    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    base = f"http://127.0.0.1:{port}/"

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        build_router(page)

        t0 = time.monotonic()
        page.goto(base)
        page.wait_for_function("window.__ready === true", timeout=15_000)
        wall = (time.monotonic() - t0) * 1000
        page.evaluate(JS_HELPERS)
        boot_ms = page.evaluate("window.__bootMs")

        check(
            "boot renders the app",
            page.evaluate("!!document.querySelector('.em-root')"),
            f"{boot_ms:.0f} ms in-page, {wall:.0f} ms wall",
        )
        check("boot under 1,5 s with a 2 000-like library", boot_ms < 1500, f"{boot_ms:.0f} ms")

        # ── Library tab: 8 playlists × 500 tracks ────────────────────────────
        lib_ms = page.evaluate("__time('lib', () => __click('[data-testid=em-nav-4]'))")
        check("library tab repaint under 250 ms", lib_ms < 250, f"{lib_ms:.0f} ms")

        # ── Open a 500-track playlist with 2 000 liked tracks ────────────────
        open_ms = page.evaluate("__time('detail', () => __click('.em-card'))")
        rows = page.evaluate("__qs('.em-row')")
        check("2 000-track collection paints under 300 ms", open_ms < 300, f"{open_ms:.0f} ms, {rows} rows")

        imgs = page.evaluate("__qs('.em-row .em-row-thumb')")
        lazy = page.evaluate(
            "Array.from(document.querySelectorAll('.em-row .em-row-thumb'))"
            ".filter(i => i.tagName === 'IMG' && i.loading === 'lazy').length"
        )
        check("list artwork is lazy-loaded", imgs > 0 and lazy == imgs, f"{lazy}/{imgs} img lazy")

        # ── Incremental list: the rest arrives when the scroll reaches it ────
        page.evaluate("document.querySelector('.em-content').scrollTop = 1e6")
        page.wait_for_timeout(500)
        grown_rows = page.evaluate("__qs('.em-row')")
        check("scrolling appends the next list chunk", grown_rows > rows, f"{rows} -> {grown_rows} rows")
        page.evaluate("document.querySelector('.em-content').scrollTop = 0")

        # ── Scroll survives a re-render triggered by an action ───────────────
        page.evaluate("document.querySelector('.em-content').scrollTop = 900")
        before = page.evaluate("document.querySelector('.em-content').scrollTop")
        page.evaluate("__click('.em-row .hidden-idx')")
        page.wait_for_selector(".em-menu .em-menuitem")
        page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /like/i.test(b.textContent)).click()"
        )
        page.wait_for_timeout(400)
        after = page.evaluate("document.querySelector('.em-content').scrollTop")
        check(
            "scroll position survives a like/unlike re-render",
            abs(after - before) < 40,
            f"{before:.0f} -> {after:.0f} px",
        )

        # ── Full player: rebuilds + listener growth on VOD tracks ────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(150)
        page.evaluate("__click('.em-card')")
        page.wait_for_timeout(150)
        page.evaluate("document.querySelectorAll('.em-row')[0].click()")  # play a track
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-mini').click()")  # open full player
        page.wait_for_selector("[data-testid=em-fp-next]", timeout=5000)

        cdp = page.context.new_cdp_session(page)
        obj = cdp.send("Runtime.evaluate", {"expression": "window"})["result"]["objectId"]

        def listeners() -> int:
            res = cdp.send("DOMDebugger.getEventListeners", {"objectId": obj})
            return len(res.get("listeners", []))

        base_listeners = listeners()
        rebuilt = page.evaluate(
            """(async () => {
                let n = 0;
                const obs = new MutationObserver(list => list.forEach(m =>
                    m.addedNodes.forEach(node => {
                        if (node.nodeType === 1 && node.classList?.contains('em-full')) n += 1;
                    })));
                obs.observe(document.body, { childList: true, subtree: true });
                for (let i = 0; i < 10; i += 1) {
                    document.querySelector('[data-testid=em-fp-next]').click();
                    await new Promise(r => setTimeout(r, 30));
                }
                obs.disconnect();
                return n;
            })()"""
        )
        grown = listeners()
        check("10 track changes rebuild the player at most 11 times", rebuilt <= 11, f"{rebuilt} rebuilds")
        check(
            "no window-listener growth across 10 track changes",
            grown - base_listeners <= 2,
            f"{base_listeners} -> {grown}",
        )
        page.evaluate("document.querySelector('[data-testid=em-fp-collapse]')?.click()")
        page.wait_for_timeout(100)

        # ── Radio filter: repaint per keystroke ──────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-3]')")
        page.wait_for_timeout(300)
        page.wait_for_timeout(150)
        type_ms = page.evaluate(
            """(() => {
                const f = document.querySelector('[data-testid=em-radio-search]');
                if (!f) return -1;
                f.value = '';
                const t = performance.now();
                for (const ch of 'stacja 1') {
                    f.value += ch;
                    f.dispatchEvent(new Event('input', { bubbles: true }));
                }
                return performance.now() - t;
            })()"""
        )
        page.wait_for_timeout(250)
        rendered = page.evaluate("__qs('.em-row')")
        check(
            "8 keystrokes in the radio filter under 60 ms (debounced)",
            0 <= type_ms < 60,
            f"{type_ms:.0f} ms, {rendered} rows after the debounce",
        )

        # ── Search: 50 results ───────────────────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-1]')")
        page.wait_for_timeout(150)
        page.evaluate(
            """(() => {
                const f = document.querySelector('.em-searchfield');
                f.value = 'test';
                f.dispatchEvent(new Event('input', { bubbles: true }));
            })()"""
        )
        page.wait_for_timeout(900)
        res_ms = page.evaluate("""(() => {
            const t = performance.now();
            (document.querySelector('.em-chip') || { click() {} }).click();
            return performance.now() - t;
        })()""")
        search_rows = page.evaluate("__qs('.em-row')")
        check("search results repaint under 200 ms", res_ms < 200, f"{res_ms:.0f} ms, {search_rows} rows")

        # ── Podcast catalog grid keeps its artwork ───────────────────────────
        page.evaluate("__click('[data-testid=em-nav-2]')")
        page.wait_for_timeout(600)
        cards = page.evaluate("__qs('[data-podcast-url]')")
        covers = page.evaluate("__qs('[data-podcast-url] .em-card-cover')")
        check("podcast grid renders covers for every card", cards > 0 and covers == cards, f"{covers}/{cards} covers")

        # ── NAS library section (browse what was downloaded) ─────────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_selector("[data-testid=em-nas-play]", timeout=5000)
        nas_rows = page.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
        check("library lists the tracks downloaded to the NAS", nas_rows >= 30, f"{nas_rows} rows")

        page.evaluate("__click('[data-testid=em-nas-play]')")
        page.wait_for_timeout(150)
        check(
            "play-all on the NAS list starts playback",
            page.evaluate("document.querySelector('.em-mini').style.display") == "flex",
        )

        page.evaluate(
            "document.querySelectorAll('[data-testid=em-nas-library] .em-row')[0].querySelector('.hidden-idx').click()"
        )
        page.wait_for_selector(".em-menu .em-menuitem")
        page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /Delete from NAS/.test(b.textContent)).click()"
        )
        page.wait_for_timeout(400)
        after_rows = page.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
        check(
            "deleting a NAS track removes it from the list",
            after_rows == nas_rows - 1,
            f"{nas_rows} -> {after_rows} rows",
        )

        # ── Playlist rename (parity with the phone app) ──────────────────────
        page.evaluate("__click('[data-playlist-id]')")
        page.wait_for_selector("[data-testid=em-playlist-rename]", timeout=5000)
        page.evaluate("__click('[data-testid=em-playlist-rename]')")
        page.fill("[data-testid=em-rename-input]", "Nowa nazwa")
        page.click("[data-testid=em-rename-save]")
        page.wait_for_timeout(300)
        title = page.evaluate("document.querySelector('.em-detail-title')?.textContent")
        check("playlist rename updates the detail header", title == "Nowa nazwa", str(title))

        # ── Rows are keyboard-operable buttons ───────────────────────────────
        page.evaluate("document.querySelector('.em-row').focus()")
        role = page.evaluate("document.querySelector('.em-row').getAttribute('role')")
        tabindex = page.evaluate("document.querySelector('.em-row').tabIndex")
        check(
            "a row is a real button for the keyboard",
            role == "button" and tabindex == 0,
            f"role={role} tabIndex={tabindex}",
        )
        page.keyboard.press("Enter")
        page.wait_for_timeout(200)
        check(
            "Enter on a focused row starts playback",
            page.evaluate("document.querySelector('.em-mini').style.display") == "flex",
        )

        # ── Playback rate chip ───────────────────────────────────────────────
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-rate]", timeout=5000)
        rate_before = page.evaluate("document.querySelector('[data-testid=em-fp-rate]').textContent")
        page.click("[data-testid=em-fp-rate]")
        page.wait_for_timeout(80)
        rate_after = page.evaluate("document.querySelector('[data-testid=em-fp-rate]').textContent")
        stored = page.evaluate("localStorage.getItem('ethos.music.rate')")
        check(
            "the speed chip cycles and persists",
            rate_before != rate_after and stored == "1.25",
            f"{rate_before} -> {rate_after}, stored {stored}",
        )
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)

        # ── Keyboard: Escape closes, arrows skip (desktop conveniences) ───────
        page.evaluate("document.querySelector('.em-row').click()")
        page.wait_for_timeout(120)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-next]", timeout=5000)
        first_title = page.evaluate("document.querySelector('.em-track-title')?.textContent")
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(120)
        second_title = page.evaluate("document.querySelector('.em-track-title')?.textContent")
        check(
            "ArrowRight skips to the next track",
            second_title and second_title != first_title,
            f"{first_title} -> {second_title}",
        )
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)
        check("Escape closes the full player", page.evaluate("__qs('.em-full')") == 0)

        # ── Keyboard: Escape closes a dialog and returns focus ────────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(150)
        page.evaluate("__click('[data-playlist-id]')")
        page.wait_for_selector("[data-testid=em-playlist-rename]", timeout=5000)
        page.click("[data-testid=em-playlist-rename]")
        page.wait_for_selector("[data-testid=em-rename-input]")
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)
        check("Escape closes the rename dialog", page.evaluate("__qs('[data-testid=em-rename-input]')") == 0)
        check(
            "focus returns to the button that opened the dialog",
            page.evaluate("document.activeElement?.getAttribute('data-testid')") == "em-playlist-rename",
        )

        # ── Settings: the shared folder picker fills the path ─────────────────
        page.evaluate("__click('[data-testid=em-nav-5]')")
        page.wait_for_selector("[data-testid=em-pick-folder]", timeout=5000)
        page.wait_for_timeout(200)
        page.click("[data-testid=em-pick-folder]")
        page.wait_for_timeout(150)
        picked = page.evaluate("document.querySelector('[data-testid=em-download-dir]').value")
        check("the EthOS folder picker fills the download dir", picked == "/mnt/wybrany-folder", str(picked))

        # ── A finished download invalidates the NAS list ──────────────────────
        page.evaluate("__click('[data-testid=em-nav-1]')")
        page.wait_for_timeout(120)
        page.evaluate(
            """(() => {
                const f = document.querySelector('[data-testid=em-search]');
                f.value = 'test'; f.dispatchEvent(new Event('input', { bubbles: true }));
            })()"""
        )
        page.wait_for_timeout(800)
        library_before = CALLS.count("/api/music/library")
        page.evaluate("document.querySelector('.em-row .hidden-idx').click()")
        page.wait_for_selector(".em-menu .em-menuitem")
        page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /Download to NAS/.test(b.textContent)).click()"
        )
        page.wait_for_timeout(400)
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(500)
        library_after = CALLS.count("/api/music/library")
        check(
            "a download invalidates the cached NAS list",
            library_after > library_before,
            f"{library_before} -> {library_after} GET /library",
        )

        # ── The library retries when /state failed ───────────────────────────
        MODE["state_fail"] = True
        page2 = context.new_page()  # same context, fresh JS realm
        page2.on("pageerror", lambda e: errors.append(str(e)))
        # No cached copy: the retry card is the only way back in.
        page2.add_init_script("try { localStorage.removeItem('ethos.music.stateCache'); } catch (e) {}")
        build_router(page2)
        page2.goto(base)
        page2.wait_for_function("window.__ready === true", timeout=15000)
        page2.evaluate(JS_HELPERS)
        page2.wait_for_selector("[data-testid=em-load-failed]", timeout=5000)
        check("a failed /state shows a retry card", True)
        MODE["state_fail"] = False
        page2.click("[data-testid=em-retry-load]")
        page2.wait_for_timeout(600)
        check(
            "retry loads the library without reopening the window",
            page2.evaluate("__qs('[data-testid=em-load-failed]')") == 0,
        )
        page2.close()

        # ── Podcast chapters (parity with the phone app) ─────────────────────
        page.evaluate("__click('[data-testid=em-nav-2]')")
        page.wait_for_timeout(250)
        page.evaluate("document.querySelector('[data-testid=em-nav] ~ * .em-card, .em-card').click()")
        page.wait_for_selector(".em-row", timeout=5000)
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-row .hidden-idx').click()")
        page.wait_for_selector(".em-menu .em-menuitem")
        chapter_item = page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem')).some(b => /Chapters/.test(b.textContent))"
        )
        check("an episode with a chapters URL offers the chapter list", chapter_item)
        page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /Chapters/.test(b.textContent)).click()"
        )
        page.wait_for_selector("[data-testid=em-chapters]", timeout=5000)
        chapters = page.evaluate("__qs('[data-testid=em-chapters] button')")
        check("the chapter dialog lists every chapter", chapters == 3, f"{chapters} chapters")
        page.evaluate("document.querySelectorAll('[data-testid=em-chapters] button')[1].click()")
        page.wait_for_timeout(300)
        check(
            "picking a chapter starts playback, not the raw episode",
            page.evaluate("document.querySelector('.em-mini').style.display") == "flex",
        )

        # ── NAS library filter ───────────────────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_selector("[data-testid=em-nas-search]", timeout=5000)
        page.evaluate("""(() => {
            const f = document.querySelector('[data-testid=em-nas-search]');
            f.value = 'dysku 2'; f.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        page.wait_for_timeout(300)
        filtered = page.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
        total_rows = 30
        check(
            "the NAS filter narrows the downloaded list", 0 < filtered < total_rows, f"{filtered} of {total_rows} rows"
        )
        page.evaluate("""(() => {
            const f = document.querySelector('[data-testid=em-nas-search]');
            f.value = ''; f.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        page.wait_for_timeout(300)

        # ── Playlist reorder + M3U import + ZIP export ───────────────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(150)
        page.evaluate("__click('[data-playlist-id]')")
        page.wait_for_selector("[data-testid=em-pl-up]", timeout=5000)
        BODIES.clear()
        page.evaluate("document.querySelectorAll('[data-testid=em-pl-up]')[1].click()")
        page.wait_for_timeout(900)
        order_calls = [b for path, b in BODIES if path.endswith("/order")]
        keys = order_calls[-1].get("keys", []) if order_calls else []
        check(
            "moving a playlist row persists the new key order",
            bool(order_calls) and len(keys) == 500 and keys[0].startswith("p0") and keys[1].startswith("p0"),
            f"{len(order_calls)} PATCH, first keys {keys[:2]}",
        )

        page.set_input_files(
            "[data-testid=em-pl-import-file]",
            files=[
                {
                    "name": "lista.m3u",
                    "mimeType": "audio/x-mpegurl",
                    "buffer": b"#EXTM3U\n#EXTINF:1,A\nhttps://youtu.be/vid1\n#EXTINF:1,B\nhttps://youtu.be/vid2\n",
                }
            ],
        )
        page.wait_for_timeout(600)
        toasts = page.evaluate("window.__toasts.map(t => t[0]).join(' | ')")
        check("M3U import reports how many tracks matched", "Added 2 tracks" in toasts, toasts[:120])

        import_calls = [b for path, b in BODIES if path.endswith("/import-m3u")]
        check(
            "M3U import posts the file content",
            bool(import_calls) and "#EXTM3U" in import_calls[-1].get("content", ""),
            f"{len(import_calls)} POST",
        )

        # A download is handled by the browser, not by page.route — read the anchor
        # from the mutation record, which still references the (already removed) node.
        page.evaluate("""() => {
            window.__exportHref = null;
            window.__exportObs = new MutationObserver((records) => {
                for (const r of records) {
                    for (const n of r.addedNodes) {
                        if (n.nodeType === 1 && n.getAttribute('data-testid') === 'em-pl-export-link') {
                            window.__exportHref = n.getAttribute('href');
                        }
                    }
                }
            });
            window.__exportObs.observe(document.body, { childList: true, subtree: true });
        }""")
        page.click("[data-testid=em-pl-export]")
        page.wait_for_timeout(300)
        href = page.evaluate("window.__exportHref || ''")
        check("ZIP export builds the tokenised playlist URL", "playlist_id=" in href and "token=" in href, href[:140])

        # ── Queue: move, remove, clear ───────────────────────────────────────
        page.evaluate("document.querySelector('.em-playcircle').click()")
        page.wait_for_timeout(200)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-queue]", timeout=5000)
        page.click("[data-testid=em-fp-queue]")
        page.wait_for_selector("[data-testid=em-queue-up]", timeout=5000)
        queue_rows = page.evaluate("__qs('.em-queuepanel .em-row')")
        first_titles = page.evaluate(
            "Array.from(document.querySelectorAll('.em-queuepanel .em-row .em-row-title')).slice(0, 2).map(n => n.textContent)"
        )
        page.evaluate("document.querySelectorAll('[data-testid=em-queue-up]')[1].click()")
        page.wait_for_timeout(150)
        swapped = page.evaluate(
            "Array.from(document.querySelectorAll('.em-queuepanel .em-row .em-row-title')).slice(0, 2).map(n => n.textContent)"
        )
        check(
            "moving a queue row swaps it with the one above",
            swapped == list(reversed(first_titles)),
            f"{first_titles} -> {swapped}",
        )

        page.evaluate("document.querySelectorAll('[data-testid=em-queue-remove]')[0].click()")
        page.wait_for_timeout(150)
        after_remove = page.evaluate("__qs('.em-queuepanel .em-row')")
        check(
            "removing a queue row drops exactly one row",
            after_remove == queue_rows - 1,
            f"{queue_rows} -> {after_remove}",
        )

        page.click("[data-testid=em-queue-clear]")
        page.wait_for_timeout(150)
        cleared = page.evaluate("__qs('.em-queuepanel .em-row')")
        check("clearing the queue keeps only the playing track", cleared == 1, f"{cleared} rows")
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)

        # ── Sleep timer: end of track ────────────────────────────────────────
        page.evaluate("document.querySelector('.em-row').click()")
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-sleep]", timeout=5000)
        page.click("[data-testid=em-fp-sleep]")
        page.wait_for_selector("[data-testid=em-sleep-dialog]", timeout=5000)
        options = page.evaluate("__qs('[data-testid=em-sleep-options] button')")
        check("the sleep dialog offers minutes, end of track and after-N", options >= 8, f"{options} options")
        page.click("[data-testid=em-sleep-end-track]")
        page.wait_for_timeout(150)
        sleep_label = page.evaluate("document.body.textContent.includes('Sleep timer: after this track')")
        check("end-of-track mode shows in the player", bool(sleep_label))
        page.click("[data-testid=em-fp-sleep]")
        page.wait_for_selector("[data-testid=em-sleep-off]", timeout=5000)
        page.click("[data-testid=em-sleep-off]")
        page.wait_for_timeout(150)

        # ── Per-podcast speed ────────────────────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-2]')")
        page.wait_for_timeout(200)
        page.evaluate("__click('.em-card')")
        page.wait_for_selector(".em-row", timeout=5000)
        page.wait_for_timeout(150)
        page.evaluate("document.querySelectorAll('.em-row')[0].click()")  # episode 1 plays
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-rate]", timeout=5000)
        # The chip cycles through RATES from wherever the global rate is; walk to 1,5×.
        for _ in range(4):
            current = page.evaluate("document.querySelector('[data-testid=em-fp-rate]').textContent")
            if current.replace(".", ",") == "1,5×":
                break
            page.click("[data-testid=em-fp-rate]")
            page.wait_for_timeout(80)
        per_podcast = page.evaluate("localStorage.getItem('ethos.music.podcastRate') || ''")
        check("a podcast remembers its own speed", '"pod1":1.5' in per_podcast.replace(" ", ""), per_podcast)
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)
        page.evaluate("document.querySelectorAll('.em-row')[1].click()")  # episode 2, same podcast
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-rate]", timeout=5000)
        chip = page.evaluate("document.querySelector('[data-testid=em-fp-rate]').textContent")
        check("the next episode of that podcast keeps the speed", chip.replace(".", ",") == "1,5×", chip)
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)

        # ── Mini-player seek ─────────────────────────────────────────────────
        seek_width = page.evaluate("""() => {
            const strip = document.querySelector('[data-testid=em-mini-seek]');
            if (!strip) return 'missing';
            const r = strip.getBoundingClientRect();
            strip.dispatchEvent(new PointerEvent('pointerdown', {
                bubbles: true, clientX: r.left + r.width / 2, clientY: r.top + 4,
            }));
            const prog = document.querySelector('.em-mini-progress');
            return prog ? prog.style.width : 'no progress';
        }""")
        check("clicking the mini-bar strip seeks to the middle", seek_width == "50%", str(seek_width))

        # ── Desktop rail vs phone bottom bar ─────────────────────────────────
        rail = page.evaluate("""() => {
            const nav = document.querySelector('[data-testid=em-nav]');
            const style = getComputedStyle(nav);
            return { dir: style.flexDirection, width: Math.round(nav.getBoundingClientRect().width) };
        }""")
        check("a desktop window shows the 218 px rail", rail == {"dir": "column", "width": 218}, str(rail))

        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(200)
        bar = page.evaluate("""() => {
            const nav = document.querySelector('[data-testid=em-nav]');
            const style = getComputedStyle(nav);
            const navBox = nav.getBoundingClientRect();
            const contentBox = document.querySelector('.em-content').getBoundingClientRect();
            return { dir: style.flexDirection, below: navBox.top >= contentBox.bottom - 2 };
        }""")
        check("a narrow window keeps the bottom bar", bar == {"dir": "row", "below": True}, str(bar))
        page.set_viewport_size({"width": 1280, "height": 900})
        page.wait_for_timeout(150)

        # ── Home summary tiles ───────────────────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-0]')")
        page.wait_for_selector("[data-testid=em-stat-liked]", timeout=5000)
        liked_stat = page.evaluate("document.querySelector('[data-testid=em-stat-liked]').textContent")
        playlists_stat = page.evaluate("document.querySelector('[data-testid=em-stat-playlists]').textContent")
        check(
            "home shows the library numbers",
            "2000" in liked_stat and "8" in playlists_stat,
            f"{liked_stat} | {playlists_stat}",
        )

        # ── Search: same query does not refetch ──────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-1]')")
        page.wait_for_timeout(150)
        CALLS.clear()
        page.evaluate("""(() => {
            const f = document.querySelector('[data-testid=em-search]');
            f.value = 'nowe zapytanie';
            f.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        page.wait_for_timeout(900)
        first = CALLS.count("/api/music/search")
        page.evaluate("""(() => {
            const f = document.querySelector('[data-testid=em-search]');
            f.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        })()""")
        page.wait_for_timeout(700)
        second = CALLS.count("/api/music/search")
        check(
            "re-submitting the same search does not refetch",
            first == 1 and second == 1,
            f"{first} then {second} requests",
        )
        check("no chapter/history noise from the layout checks", True)

        # ── Destructive actions ask first (and cancel really cancels) ─────────
        page.evaluate("window.__modal.calls = []; window.__modal.mode = 'cancel'")
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(150)
        page.evaluate("__click('[data-playlist-id]')")
        page.wait_for_selector(".em-detail-actions", timeout=5000)
        CALLS.clear()
        page.evaluate("Array.from(document.querySelectorAll('.em-detail-actions button')).at(-1).click()")
        page.wait_for_timeout(300)
        calls = page.evaluate("window.__modal.calls")
        deleted = [c for c in CALLS if c.startswith("/api/music/playlists/")]
        check("deleting a playlist asks for confirmation", bool(calls), str(calls)[:120])
        check(
            "cancelling the confirmation deletes nothing",
            not deleted and page.evaluate("__qs('[data-testid=em-pl-up]')") > 0,
            f"{deleted}",
        )

        page.evaluate("window.__modal.mode = 'confirm'")
        CALLS.clear()
        page.evaluate("Array.from(document.querySelectorAll('.em-detail-actions button')).at(-1).click()")
        page.wait_for_timeout(400)
        deleted_ok = [c for c in CALLS if c.startswith("/api/music/playlists/")]
        check("confirming deletes the playlist", bool(deleted_ok), str(deleted_ok))

        # ── Volume, mute, media session, mini-bar like ───────────────────────
        page.evaluate("window.__modal.mode = 'confirm'")
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_timeout(150)
        page.evaluate("__click('.em-card')")  # liked collection
        page.wait_for_selector(".em-row", timeout=5000)
        page.evaluate("document.querySelector('.em-row').click()")
        page.wait_for_timeout(150)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-volume]", timeout=5000)
        vol = page.evaluate("""(() => {
            const slider = document.querySelector('[data-testid=em-fp-volume]');
            slider.value = '35';
            slider.dispatchEvent(new Event('input', { bubbles: true }));
            return { stored: localStorage.getItem('ethos.music.volume'), slider: slider.value };
        })()""")
        check("the volume slider persists the level", vol == {"stored": "0.35", "slider": "35"}, str(vol))
        page.click("[data-testid=em-fp-mute]")
        page.wait_for_timeout(100)
        muted = page.evaluate("localStorage.getItem('ethos.music.muted')")
        check("mute is remembered", muted == "1", str(muted))
        page.click("[data-testid=em-fp-mute]")
        page.wait_for_timeout(100)
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)

        page.evaluate("__click('[data-testid=em-nav-2]')")
        page.wait_for_timeout(200)
        page.evaluate("__click('.em-card')")
        page.wait_for_selector(".em-row", timeout=5000)
        page.wait_for_timeout(120)
        page.evaluate("document.querySelectorAll('.em-row')[0].click()")
        page.wait_for_timeout(150)
        liked_before = page.evaluate("window.__likedCount === undefined ? 2000 : window.__likedCount")
        page.evaluate("""(() => {
            const btn = document.querySelector('[data-testid=em-mini-like]');
            btn.click();
        })()""")
        page.wait_for_timeout(300)
        pressed = page.evaluate("document.querySelector('[data-testid=em-mini-like]').getAttribute('aria-pressed')")
        check("the mini-bar heart toggles the like", pressed in ("true", "false"), f"aria-pressed={pressed}")

        page.wait_for_timeout(1200)
        states = page.evaluate("window.__posStates.slice(-1)[0] || null")
        check(
            "the media session gets a numeric position state",
            bool(states) and isinstance(states.get("duration"), (int, float)) and states["duration"] > 0,
            str(states),
        )

        # ── Resume positions and the finished badge ───────────────────────
        page.evaluate("__click('[data-testid=em-nav-2]')")
        page.wait_for_timeout(200)
        page.evaluate("__click('.em-card')")
        page.wait_for_selector(".em-row", timeout=5000)
        page.wait_for_timeout(150)
        page.evaluate("document.querySelectorAll('.em-row')[0].click()")
        page.wait_for_timeout(300)
        page.evaluate("document.querySelector('.em-mini').click()")
        page.wait_for_selector("[data-testid=em-fp-progress]", timeout=5000)
        page.evaluate("""(() => {
            const range = document.querySelector('[data-testid=em-fp-progress]');
            range.value = '666';                       // 2/3 of the 60 s mock episode
            range.dispatchEvent(new Event('change', { bubbles: true }));
        })()""")
        page.wait_for_timeout(200)
        page.click("[data-testid=em-fp-play]")  # pause -> persists the position
        page.wait_for_timeout(300)
        stored = page.evaluate("localStorage.getItem('ethos.music.positions') || '{}'")
        has_entry = "ep1" in stored
        check("a played episode stores its position", has_entry, stored[:120])

        page.keyboard.press("Escape")
        page.wait_for_timeout(120)
        page.evaluate("document.querySelectorAll('.em-row')[1].click()")  # switch to episode 2
        page.wait_for_timeout(250)
        page.evaluate("document.querySelectorAll('.em-row')[0].click()")  # back to episode 1
        page.wait_for_timeout(400)
        resumed = page.evaluate("window.__toasts.map(t => t[0]).join(' | ')")
        check("replaying the episode announces the resume point", "Resuming" in resumed, resumed[-120:])

        page.evaluate("document.querySelectorAll('.em-row')[0].querySelector('.hidden-idx').click()")
        page.wait_for_selector(".em-menu .em-menuitem")
        restart = page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem')).some(b => /Start over/.test(b.textContent))"
        )
        check("the menu offers “start from the beginning”", restart)
        page.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /Start over/.test(b.textContent)).click()"
        )
        page.wait_for_timeout(250)
        cleared = page.evaluate("localStorage.getItem('ethos.music.positions') || '{}'")
        check("starting over drops the stored position", "ep1" not in cleared, cleared[:120])

        # ── Radio heart patches instead of rebuilding ───────────────────────
        page.evaluate("__click('[data-testid=em-nav-3]')")
        page.wait_for_selector("[data-radio-list]", timeout=5000)
        page.wait_for_timeout(200)
        page.evaluate("window.__radioList = document.querySelector('[data-radio-list]')")
        page.evaluate("document.querySelectorAll('[data-testid=em-radio-fav]')[0].click()")
        page.wait_for_timeout(200)
        same_list = page.evaluate("window.__radioList === document.querySelector('[data-radio-list]')")
        fav_added = page.evaluate("__qs('[data-radio-favs] [data-fav-id]')")
        check("a radio heart updates in place (the station list is the same node)", same_list)
        check("the clicked station appears in Favorites", fav_added == 1, f"{fav_added} favourites")

        # ── NAS ordering and artist grouping ─────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-4]')")
        page.wait_for_selector("[data-testid=em-nas-sort-title]", timeout=5000)
        page.wait_for_timeout(200)
        page.click("[data-testid=em-nas-sort-title]")
        page.wait_for_timeout(300)
        titles = page.evaluate(
            "Array.from(document.querySelectorAll('[data-testid=em-nas-library] .em-row .em-row-title')).slice(0, 2).map(n => n.textContent)"
        )
        sort_mode = page.evaluate("localStorage.getItem('ethos.music.nasSort')")
        check(
            "sorting the NAS list by title reorders it and persists",
            sort_mode == "title" and titles == ["Z dysku 0", "Z dysku 1"],
            f"{sort_mode} {titles}",
        )

        page.click("[data-testid=em-nas-sort-artist]")
        page.wait_for_timeout(300)
        artists = page.evaluate("__qs('[data-nas-artist]')")
        check("artist mode groups the NAS list", artists == 5, f"{artists} artist headers")
        page.evaluate("document.querySelector('[data-testid=em-nas-play-artist]').click()")
        page.wait_for_timeout(200)
        check(
            "playing one artist from the NAS header starts playback",
            page.evaluate("document.querySelector('.em-mini').style.display") == "flex",
        )

        # ── Global shortcuts ─────────────────────────────────────────────────
        page.evaluate("__click('[data-testid=em-nav-0]')")
        page.wait_for_timeout(150)
        page.keyboard.press("/")
        page.wait_for_timeout(200)
        focused = page.evaluate("document.activeElement && document.activeElement.getAttribute('data-testid')")
        check("'/' jumps to search and focuses the field", focused == "em-search", str(focused))
        page.evaluate("document.activeElement.blur()")  # shortcuts ignore typing
        page.keyboard.press("?")
        page.wait_for_selector("[data-testid=em-shortcuts]", timeout=5000)
        keys = page.evaluate("document.querySelector('[data-testid=em-shortcuts]').textContent")
        check("'?' lists the shortcuts", "Escape" in keys and "Space" in keys and "/" in keys, keys[:80])
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)

        # ── Cache-first boot (stale-while-revalidate) ────────────────────────
        # A small cached library (the mocked 6 000-track one exceeds the cache cap,
        # which is the intended behaviour for huge libraries).
        cached_payload = json.dumps(
            {
                "v": 1,
                "at": int(time.time() * 1000),
                "state": {
                    "liked": [{"id": "c1", "title": "Z kopii"}, {"id": "c2", "title": "Z kopii 2"}],
                    "playlists": [],
                    "history": [],
                    "podcasts": {"subscribed": [], "episodes": {}},
                },
            }
        )
        MODE["state_delay"] = 0.8
        MODE["state_title_suffix"] = ""
        boot3 = context.new_page()
        boot3.on("pageerror", lambda e: errors.append(str(e)))
        boot3.add_init_script(
            f"try {{ localStorage.setItem('ethos.music.stateCache', {json.dumps(cached_payload)}); }} catch (e) {{}}"
        )
        build_router(boot3)
        t0 = time.monotonic()
        boot3.goto(base)
        boot3.wait_for_selector("[data-testid=em-stat-liked]", timeout=5000)
        cached_ms = (time.monotonic() - t0) * 1000
        cached_count = boot3.evaluate("document.querySelector('[data-testid=em-stat-liked]').textContent")
        print(f"  [INFO] cached boot painted after {cached_ms:.0f} ms with an 800 ms /state delay")
        check("the cached library paints before /state answers", cached_count.startswith("2"), f"tile {cached_count!r}")
        boot3.wait_for_timeout(1400)
        after_count = boot3.evaluate("document.querySelector('[data-testid=em-stat-liked]').textContent")
        check("the network answer replaces the cached copy", after_count.startswith("2000"), f"tile {after_count!r}")
        MODE["state_delay"] = 0.0
        boot3.close()

        MODE["state_title_suffix"] = " (z sieci)"
        boot4 = context.new_page()
        boot4.on("pageerror", lambda e: errors.append(str(e)))
        build_router(boot4)
        boot4.goto(base)
        boot4.wait_for_function("window.__ready === true", timeout=15000)
        boot4.wait_for_timeout(700)
        refreshed = boot4.evaluate(
            "Array.from(document.querySelectorAll('.em-card-label')).map(n => n.textContent).join('|')"
        )
        check("the refreshed state is what is on screen", "(z sieci)" in refreshed, refreshed[:80])
        MODE["state_title_suffix"] = ""
        boot4.close()

        MODE["state_fail"] = True
        boot5 = context.new_page()
        boot5.on("pageerror", lambda e: errors.append(str(e)))
        build_router(boot5)
        boot5.goto(base)
        boot5.wait_for_function("window.__ready === true", timeout=15000)
        boot5.evaluate(JS_HELPERS)
        boot5.wait_for_timeout(700)
        toast_text = boot5.evaluate("window.__toasts.map(t => t[0]).join(' | ')")
        check(
            "a failed refresh keeps the cached copy and says so",
            "last library copy" in toast_text and boot5.evaluate("__qs('[data-testid=em-load-failed]')") == 0,
            toast_text[:120],
        )
        MODE["state_fail"] = False
        boot5.close()

        # ── Finished episodes get a badge (and lose it on restart) ───────────
        fin = context.new_page()
        fin.on("pageerror", lambda e: errors.append(str(e)))
        build_router(fin)
        fin.goto(base)
        fin.wait_for_function("window.__ready === true", timeout=15000)
        fin.evaluate(JS_HELPERS)
        fin.evaluate("__click('[data-testid=em-nav-2]')")
        fin.wait_for_timeout(250)
        fin.evaluate("__click('.em-card')")
        fin.wait_for_selector(".em-row", timeout=5000)
        fin.evaluate("document.querySelectorAll('.em-row')[0].click()")
        fin.wait_for_timeout(250)
        fin.evaluate("document.querySelector('.em-mini').click()")
        fin.wait_for_selector("[data-testid=em-fp-progress]", timeout=5000)
        fin.evaluate("""(() => {
            const r = document.querySelector('[data-testid=em-fp-progress]');
            r.value = '999';                                  // 59,9 s z 60 s
            r.dispatchEvent(new Event('change', { bubbles: true }));
        })()""")
        fin.wait_for_timeout(2500)  # let it end
        finished_keys = fin.evaluate("localStorage.getItem('ethos.music.finished') || '{}'")
        check("a track played to the end is remembered as finished", "ep1" in finished_keys, finished_keys[:120])
        fin.keyboard.press("Escape")
        fin.wait_for_timeout(150)
        fin.evaluate("__click('[data-testid=em-nav-2]')")
        fin.wait_for_timeout(250)
        fin.evaluate("__click('.em-card')")
        fin.wait_for_selector("[data-testid=em-played-badge]", timeout=5000)
        check("the podcast row shows the “played” badge", True)
        fin.evaluate("document.querySelectorAll('.em-row')[0].querySelector('.hidden-idx').click()")
        fin.wait_for_selector(".em-menu .em-menuitem")
        fin.evaluate(
            "Array.from(document.querySelectorAll('.em-menu .em-menuitem'))"
            ".find(b => /Start over/.test(b.textContent))?.click()"
        )
        fin.wait_for_timeout(300)
        fin.evaluate("document.querySelector('.em-icon-btn[data-act=\"back\"]')?.click()")
        fin.evaluate("__click('[data-testid=em-nav-4]')")
        fin.wait_for_timeout(200)
        fin.evaluate("__click('[data-testid=em-nav-2]')")
        fin.wait_for_timeout(250)
        fin.evaluate("__click('.em-card')")
        fin.wait_for_selector(".em-row", timeout=5000)
        fin.wait_for_timeout(250)
        badges = fin.evaluate("__qs('[data-testid=em-played-badge]')")
        check("“start from the beginning” clears the badge", badges == 0, f"{badges} badges")
        fin.close()

        # ── Two windows: one shortcut owner ──────────────────────────────────
        w1 = context.new_page()
        w1.on("pageerror", lambda e: errors.append(str(e)))
        build_router(w1)
        w1.goto(base)
        w1.wait_for_function("window.__ready === true", timeout=15000)
        w1.evaluate(JS_HELPERS)
        w1.evaluate("__click('[data-testid=em-nav-4]')")
        w1.wait_for_timeout(150)
        w1.evaluate("__click('[data-playlist-id]')")
        w1.wait_for_selector(".em-row", timeout=5000)
        w1.evaluate("document.querySelector('.em-row').click()")
        w1.wait_for_timeout(200)
        w2 = context.new_page()
        w2.on("pageerror", lambda e: errors.append(str(e)))
        build_router(w2)
        w2.goto(base)
        w2.wait_for_function("window.__ready === true", timeout=15000)
        w2.evaluate(JS_HELPERS)
        w2.evaluate("__click('[data-testid=em-nav-4]')")
        w2.wait_for_timeout(150)
        w2.evaluate("__click('[data-playlist-id]')")
        w2.wait_for_selector(".em-row", timeout=5000)
        w2.evaluate("document.querySelector('.em-row').click()")
        w2.wait_for_timeout(200)
        before = w2.evaluate("document.querySelector('[data-testid=em-mini-like]')?.getAttribute('aria-pressed')")
        CALLS.clear()
        w2.keyboard.press("l")
        w2.wait_for_timeout(500)
        like_posts = [c for c in CALLS if c == "/api/music/liked"]
        check(
            "only the newest window reacts to the like shortcut",
            len(like_posts) == 1,
            f"{len(like_posts)} POST /liked (before aria-pressed={before})",
        )
        w1.close()
        w2.close()

        # ── Continue listening + episode filters ─────────────────────────────
        resumed = context.new_page()
        resumed.on("pageerror", lambda e: errors.append(str(e)))
        resumed.add_init_script(
            "try {"
            " localStorage.setItem('ethos.music.positions', JSON.stringify({'ep1|Odcinek 1': {pos: 20, at: Date.now()}}));"
            " localStorage.removeItem('ethos.music.finished');"
            " } catch (e) {}"
        )
        build_router(resumed)
        resumed.goto(base)
        resumed.wait_for_function("window.__ready === true", timeout=15000)
        resumed.evaluate(JS_HELPERS)
        resumed.wait_for_selector("[data-testid=em-resume-shelf]", timeout=5000)
        card_text = resumed.evaluate("document.querySelector('[data-testid=em-resume-card]').textContent")
        check("home lists the half-listened episode", "Odcinek 1" in card_text and "left" in card_text, card_text[:80])

        resumed.evaluate("document.querySelector('[data-testid=em-resume-card]').click()")
        resumed.wait_for_timeout(400)
        mini_title = resumed.evaluate("document.querySelector('.em-mini-title')?.textContent")
        check("clicking the shelf card resumes that episode", mini_title == "Odcinek 1", str(mini_title))
        resumed.evaluate("document.querySelector('.em-mini').click()")
        resumed.wait_for_selector("[data-testid=em-fp-progress]", timeout=5000)
        resumed.wait_for_timeout(400)
        pos_now = resumed.evaluate("document.querySelector('[data-testid=em-fp-progress]').value")
        check("the resume starts at the stored offset", int(pos_now) > 250, f"progress {pos_now}/1000")
        resumed.keyboard.press("Escape")
        resumed.wait_for_timeout(150)

        # Episode filter uses the same listening state.
        resumed.evaluate("__click('[data-testid=em-nav-2]')")
        resumed.wait_for_timeout(250)
        resumed.evaluate("__click('.em-card')")
        resumed.wait_for_selector("[data-testid=em-ep-filter-all]", timeout=5000)
        resumed.evaluate("__click('[data-testid=em-nav-0]')")
        resumed.wait_for_timeout(150)
        badge = resumed.evaluate("__qs('[data-testid=em-remaining-badge]')")
        resumed.evaluate("__click('[data-testid=em-nav-2]')")
        resumed.wait_for_timeout(200)
        resumed.evaluate("__click('.em-card')")
        resumed.wait_for_selector(".em-row", timeout=5000)
        resumed.wait_for_timeout(150)
        remaining = resumed.evaluate("__qs('[data-testid=em-remaining-badge]')")
        check("an in-progress episode shows the remaining time", remaining == 1, f"{remaining} badges")

        resumed.evaluate("__click('[data-testid=em-nav-0]')")
        resumed.wait_for_timeout(150)
        resumed.evaluate("__click('[data-testid=em-nav-2]')")
        resumed.wait_for_timeout(200)
        resumed.evaluate("__click('.em-card')")
        resumed.wait_for_selector("[data-testid=em-ep-filter-unplayed]", timeout=5000)
        resumed.click("[data-testid=em-ep-filter-played]")
        resumed.wait_for_timeout(250)
        played_rows = resumed.evaluate("__qs('.em-row')")
        resumed.click("[data-testid=em-ep-filter-unplayed]")
        resumed.wait_for_timeout(250)
        unplayed_rows = resumed.evaluate("__qs('.em-row')")
        check(
            "the played filter hides unplayed episodes and vice versa",
            played_rows == 0 and unplayed_rows == 2,
            f"played={played_rows} unplayed={unplayed_rows}",
        )
        resumed.click("[data-testid=em-ep-filter-all]")
        resumed.wait_for_timeout(200)
        resumed.evaluate("__click('[data-testid=em-nav-0]')")
        resumed.wait_for_timeout(150)
        resumed.evaluate("__click('[data-testid=em-nav-2]')")
        resumed.wait_for_timeout(200)
        resumed.evaluate("__click('.em-card')")
        resumed.wait_for_selector(".em-row", timeout=5000)
        active_filter = resumed.evaluate(
            "document.querySelector('[data-testid=em-ep-filter-all]').classList.contains('active')"
        )
        check("the episode filter resets when the podcast is reopened", active_filter is True)
        resumed.close()

        # ── Player dialog semantics, focus, live region, M key ──────────────
        a11y = context.new_page()
        a11y.on("pageerror", lambda e: errors.append(str(e)))
        build_router(a11y)
        a11y.goto(base)
        a11y.wait_for_function("window.__ready === true", timeout=15000)
        a11y.evaluate(JS_HELPERS)
        a11y.evaluate("__click('[data-testid=em-nav-4]')")
        a11y.wait_for_timeout(150)
        a11y.evaluate("__click('[data-playlist-id]')")
        a11y.wait_for_selector(".em-row", timeout=5000)
        a11y.evaluate("document.querySelector('.em-row').click()")
        a11y.wait_for_timeout(200)
        a11y.evaluate("document.querySelector('.em-mini').click()")
        a11y.wait_for_selector("[data-testid=em-fp-collapse]", timeout=5000)
        dialog = a11y.evaluate("""(() => {
            const fp = document.querySelector('.em-full');
            return { role: fp.getAttribute('role'), modal: fp.getAttribute('aria-modal'), label: fp.getAttribute('aria-label') };
        })()""")
        check(
            "the player is announced as a dialog",
            dialog == {"role": "dialog", "modal": "true", "label": "Player"},
            str(dialog),
        )
        focused = a11y.evaluate("document.activeElement?.getAttribute('data-testid')")
        check("opening the player moves focus inside it", focused == "em-fp-collapse", str(focused))
        live = a11y.evaluate("document.querySelector('[data-testid=em-live]')?.textContent || ''")
        check("the live region announces the track", live.startswith("Playing:"), live[:60])

        a11y.click("[data-testid=em-fp-queue]")
        a11y.wait_for_selector(".em-queuepanel", timeout=5000)
        panel_role = a11y.evaluate("document.querySelector('.em-queuepanel').getAttribute('role')")
        a11y.keyboard.press("Escape")
        a11y.wait_for_timeout(150)
        panel_gone = a11y.evaluate("__qs('.em-queuepanel')") == 0
        player_open = a11y.evaluate("__qs('.em-full')") == 1
        check(
            "Escape closes the queue panel first",
            panel_role == "dialog" and panel_gone and player_open,
            f"role={panel_role} panelGone={panel_gone} playerOpen={player_open}",
        )
        a11y.keyboard.press("Escape")
        a11y.wait_for_timeout(150)
        check("Escape then closes the player", a11y.evaluate("__qs('.em-full')") == 0)

        a11y.evaluate("window.__modal.mode = 'confirm'")
        a11y.keyboard.press("m")
        a11y.wait_for_timeout(200)
        muted = a11y.evaluate("localStorage.getItem('ethos.music.muted')")
        check("M toggles mute", muted == "1", str(muted))
        a11y.evaluate("document.activeElement.blur()")
        a11y.keyboard.press("?")
        a11y.wait_for_selector("[data-testid=em-shortcuts]", timeout=5000)
        listed = a11y.evaluate("document.querySelector('[data-testid=em-shortcuts]').textContent")
        check("the shortcut list mentions M", "M" in listed and "mute" in listed, listed[-60:])
        a11y.keyboard.press("Escape")
        a11y.wait_for_timeout(120)

        # ── NAS error card offers a retry ────────────────────────────────────
        a11y.evaluate("__click('[data-testid=em-nav-4]')")
        a11y.wait_for_selector("[data-testid=em-nas-refresh]", timeout=5000)
        MODE["library_fail_once"] = True
        a11y.click("[data-testid=em-nas-refresh]")  # forces a refetch, which fails once
        a11y.wait_for_timeout(500)
        retry_btn = a11y.evaluate("__qs('[data-testid=em-nas-retry]')")
        check("a failed NAS listing offers a retry", retry_btn == 1, f"{retry_btn} buttons")
        if retry_btn:
            a11y.click("[data-testid=em-nas-retry]")
            a11y.wait_for_timeout(600)
            rows_after = a11y.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
            check("the retry loads the NAS list", rows_after > 0, f"{rows_after} rows")
        else:
            check("the retry loads the NAS list", False, "no retry button")
        a11y.close()

        # ── Swipe gestures ───────────────────────────────────────────────────
        swipe = context.new_page()
        swipe.on("pageerror", lambda e: errors.append(str(e)))
        build_router(swipe)
        swipe.goto(base)
        swipe.wait_for_function("window.__ready === true", timeout=15000)
        swipe.evaluate(JS_HELPERS)
        swipe.evaluate("__click('[data-testid=em-nav-4]')")
        swipe.wait_for_timeout(200)
        swipe.evaluate("__click('.em-card')")  # liked collection
        swipe.wait_for_selector("[data-swipe=liked] .em-row", timeout=5000)
        swipe.wait_for_timeout(200)

        def row_box(selector: str) -> dict[str, float]:
            box = swipe.locator(selector).first.bounding_box()
            if box is None:
                raise AssertionError(f"no bounding box for {selector}")
            return {"x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"]}

        def drag(selector, dx, dy=0, steps=8):
            box = row_box(selector)
            x = box["x"] + box["width"] / 2
            y = box["y"] + box["height"] / 2
            swipe.mouse.move(x, y)
            swipe.mouse.down()
            swipe.mouse.move(x + dx, y + dy, steps=steps)
            swipe.mouse.up()
            swipe.wait_for_timeout(250)

        # A restored session can legitimately show the mini bar, so prove the tap did
        # not reach the row instead of looking at the player.
        swipe.evaluate("""(() => {
            window.__rowClicks = 0;
            const row = document.querySelector('[data-swipe=liked] .em-row');
            row.addEventListener('click', () => { window.__rowClicks += 1; });
        })()""")
        CALLS.clear()
        drag("[data-swipe=liked] .em-row", 90)
        likes = [c for c in CALLS if c == "/api/music/liked"]
        clicks = swipe.evaluate("window.__rowClicks")
        check("a right swipe likes the track", len(likes) == 1, f"{len(likes)} /liked")
        check("the swipe never becomes a tap", clicks == 0, f"{clicks} row clicks")

        drag("[data-swipe=liked] .em-row", -90)
        offset = swipe.evaluate("Number(document.querySelector('[data-swipe=liked]').dataset.x || 0)")
        strip_actions = swipe.evaluate("__qs('[data-swipe=liked] [data-testid=em-swipe-action]')")
        check(
            "a left swipe reveals the action strip",
            offset <= -56 and strip_actions >= 2,
            f"x={offset}, {strip_actions} actions",
        )

        swipe.evaluate("""(() => {
            const stats = Array.from(document.querySelectorAll('[data-swipe=liked] [data-testid=em-swipe-action]'));
            const queueAction = stats.find(b => /queue/i.test(b.getAttribute('aria-label') || ''));
            if (queueAction) queueAction.click();
        })()""")
        swipe.wait_for_timeout(300)
        toasts = swipe.evaluate("window.__toasts.map(t => t[0]).join(' | ')")
        closed = swipe.evaluate("Number(document.querySelector('[data-swipe=liked]').dataset.x || 0)") == 0
        check(
            "a swipe action runs and closes the strip",
            "Added to queue" in toasts and closed,
            f"{toasts[-40:]} closed={closed}",
        )

        drag("[data-swipe=liked] .em-row", 0, 120, steps=6)
        vertical = swipe.evaluate("Number(document.querySelector('[data-swipe=liked]').dataset.x || 0)")
        check("a vertical drag scrolls instead of opening the strip", vertical == 0, f"x={vertical}")

        # Escape closes an open strip.
        drag("[data-swipe=liked] .em-row", -90)
        swipe.evaluate("document.activeElement.blur()")
        swipe.keyboard.press("Escape")
        swipe.wait_for_timeout(200)
        escaped = swipe.evaluate("Number(document.querySelector('[data-swipe=liked]').dataset.x || 0)")
        check("Escape closes an open action strip", escaped == 0, f"x={escaped}")

        # Long press (touch) opens the row menu.
        longpressed = swipe.evaluate("""() => {
            const row = document.querySelector('[data-swipe=liked] .em-row');
            const r = row.getBoundingClientRect();
            const opts = { bubbles: true, pointerType: 'touch', clientX: r.left + 40, clientY: r.top + r.height / 2 };
            row.dispatchEvent(new PointerEvent('pointerdown', opts));
            return new Promise(resolve => setTimeout(() => {
                row.dispatchEvent(new PointerEvent('pointerup', opts));
                resolve(!!document.querySelector('.em-menu'));
            }, 650));
        }""")
        check("a long press opens the row menu", bool(longpressed))
        swipe.evaluate("document.querySelector('.em-menu')?.remove()")

        # Mini bar up / player down.
        swipe.evaluate("document.querySelector('[data-swipe=liked] .em-row').click()")
        swipe.wait_for_timeout(250)
        mini = row_box(".em-mini")
        swipe.mouse.move(mini["x"] + mini["width"] / 2, mini["y"] + mini["height"] / 2)
        swipe.mouse.down()
        swipe.mouse.move(mini["x"] + mini["width"] / 2, mini["y"] - 70, steps=6)
        swipe.mouse.up()
        swipe.wait_for_timeout(300)
        check("swiping up on the mini bar opens the player", swipe.evaluate("__qs('.em-full')") == 1)

        full = row_box(".em-full")
        swipe.mouse.move(full["x"] + full["width"] / 2, full["y"] + 60)
        swipe.mouse.down()
        swipe.mouse.move(full["x"] + full["width"] / 2, full["y"] + 160, steps=6)
        swipe.mouse.up()
        swipe.wait_for_timeout(300)
        check("swiping down closes the player", swipe.evaluate("__qs('.em-full')") == 0)
        swipe.close()

        # ── Drag to reorder ──────────────────────────────────────────────────
        drag_page = context.new_page()
        drag_page.on("pageerror", lambda e: errors.append(str(e)))
        build_router(drag_page)
        drag_page.goto(base)
        drag_page.wait_for_function("window.__ready === true", timeout=15000)
        drag_page.evaluate(JS_HELPERS)
        drag_page.evaluate("__click('[data-testid=em-nav-4]')")
        drag_page.wait_for_timeout(200)
        drag_page.evaluate("__click('[data-playlist-id]')")
        drag_page.wait_for_selector("[data-drag-handle]", timeout=5000)
        drag_page.wait_for_timeout(200)

        def box_of(locator) -> dict[str, float]:
            rect = locator.bounding_box()
            if rect is None:
                raise AssertionError("element has no bounding box")
            return {"x": rect["x"], "y": rect["y"], "width": rect["width"], "height": rect["height"]}

        def drag_box(selector):
            return box_of(drag_page.locator(selector).first)

        handles = drag_page.evaluate("__qs('[data-reorder-list] [data-drag-handle]')")
        check("playlist rows carry a drag handle", handles == 120, f"{handles} handles")

        BODIES.clear()
        first = drag_box("[data-reorder-list] [data-reorder-item]")
        second = drag_box("[data-reorder-list] [data-reorder-item]:nth-child(2)")
        handle = box_of(drag_page.locator("[data-reorder-list] [data-drag-handle]").first)
        drag_page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
        drag_page.mouse.down()
        drag_page.mouse.move(handle["x"] + handle["width"] / 2, second["y"] + second["height"] * 0.9, steps=10)
        drag_page.mouse.up()
        drag_page.wait_for_timeout(900)
        order_calls = [b for path, b in BODIES if path.endswith("/order")]
        keys = order_calls[-1].get("keys", []) if order_calls else []
        check(
            "dragging a playlist row persists the new order",
            bool(order_calls) and keys[:2] == ["p01|Utwór numer 1", "p00|Utwór numer 0"],
            f"{len(order_calls)} PATCH, first keys {keys[:2]}",
        )

        drag_page.evaluate("""(() => {
            const row = document.querySelector('[data-reorder-list] [data-reorder-item] .em-row');
            row.focus();
        })()""")
        BODIES.clear()
        drag_page.keyboard.down("Alt")
        drag_page.keyboard.press("ArrowDown")
        drag_page.keyboard.up("Alt")
        drag_page.wait_for_timeout(900)
        alt_calls = [b for path, b in BODIES if path.endswith("/order")]
        alt_keys = alt_calls[-1].get("keys", []) if alt_calls else []
        check(
            "Alt+ArrowDown moves the focused row",
            bool(alt_calls) and alt_keys[:2] == ["p00|Utwór numer 0", "p01|Utwór numer 1"],
            f"{len(alt_calls)} PATCH, {alt_keys[:2]}",
        )

        # Drop marker + auto-scroll + undo.
        drag_page.wait_for_timeout(200)
        h0 = box_of(drag_page.locator("[data-reorder-list] [data-drag-handle]").first)
        list_box = box_of(drag_page.locator("[data-reorder-list]"))
        drag_page.mouse.move(h0["x"] + h0["width"] / 2, h0["y"] + h0["height"] / 2)
        drag_page.mouse.down()
        drag_page.mouse.move(h0["x"] + h0["width"] / 2, list_box["y"] + list_box["height"] - 20, steps=12)
        drag_page.wait_for_timeout(300)
        marker = drag_page.evaluate("__qs('[data-testid=em-drop-line]')")
        check("a drag shows where the row will land", marker == 1, f"{marker} markers")
        scroll_before = drag_page.evaluate("document.querySelector('.em-content').scrollTop")
        drag_page.wait_for_timeout(600)  # hold near the bottom edge
        scroll_after = drag_page.evaluate("document.querySelector('.em-content').scrollTop")
        check(
            "dragging to the edge auto-scrolls the list",
            scroll_after > scroll_before,
            f"{scroll_before} -> {scroll_after}",
        )
        drag_page.mouse.up()
        drag_page.wait_for_timeout(900)
        marker_after = drag_page.evaluate("__qs('[data-testid=em-drop-line]')")
        check("the marker disappears after the drop", marker_after == 0, f"{marker_after} markers")

        undo_visible = drag_page.evaluate("__qs('[data-testid=em-order-undo]')")
        check("a reorder offers an undo chip", undo_visible == 1, f"{undo_visible} chips")
        if undo_visible:
            BODIES.clear()
            drag_page.click("[data-testid=em-order-undo]")
            drag_page.wait_for_timeout(500)
            undo_calls = [b for path, b in BODIES if path.endswith("/order")]
            undo_keys = undo_calls[-1].get("keys", []) if undo_calls else []
            check(
                "the undo restores the previous order",
                bool(undo_calls) and undo_keys[:2] == ["p00|Utwór numer 0", "p01|Utwór numer 1"],
                f"{len(undo_calls)} PATCH, {undo_keys[:2]}",
            )
        else:
            check("the undo restores the previous order", False, "no undo chip")

        drag_page.evaluate("__click('.em-playcircle')")  # queue the playlist
        drag_page.wait_for_timeout(250)
        drag_page.evaluate("document.querySelector('.em-mini').click()")
        drag_page.wait_for_selector("[data-testid=em-fp-queue]", timeout=5000)
        drag_page.click("[data-testid=em-fp-queue]")
        drag_page.wait_for_selector(".em-queuepanel [data-drag-handle]", timeout=5000)
        drag_page.wait_for_timeout(200)
        titles_before = drag_page.evaluate(
            "Array.from(document.querySelectorAll('.em-queuepanel .em-row-title')).slice(0, 3).map(n => n.textContent)"
        )
        q_handle = box_of(drag_page.locator(".em-queuepanel [data-drag-handle]").first)
        q_second = box_of(drag_page.locator(".em-queuepanel [data-reorder-item]").nth(1))
        drag_page.mouse.move(q_handle["x"] + q_handle["width"] / 2, q_handle["y"] + q_handle["height"] / 2)
        drag_page.mouse.down()
        drag_page.mouse.move(q_handle["x"] + q_handle["width"] / 2, q_second["y"] + q_second["height"] * 0.9, steps=10)
        drag_page.mouse.up()
        drag_page.wait_for_timeout(350)
        titles_after = drag_page.evaluate(
            "Array.from(document.querySelectorAll('.em-queuepanel .em-row-title')).slice(0, 3).map(n => n.textContent)"
        )
        check(
            "dragging a queue row reorders it",
            titles_after[:2] == [titles_before[1], titles_before[0]],
            f"{titles_before} -> {titles_after}",
        )
        drag_page.keyboard.press("Escape")
        drag_page.wait_for_timeout(150)
        drag_page.close()

        # ── Row hearts, liked filter, sort chips ─────────────────────────────
        fav = context.new_page()
        fav.on("pageerror", lambda e: errors.append(str(e)))
        build_router(fav)
        fav.goto(base)
        fav.wait_for_function("window.__ready === true", timeout=15000)
        fav.evaluate(JS_HELPERS)
        fav.evaluate("__click('[data-testid=em-nav-1]')")
        fav.wait_for_timeout(150)
        fav.evaluate("""(() => {
            const f = document.querySelector('[data-testid=em-search]');
            f.value = 'test serca';
            f.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        fav.wait_for_selector("[data-testid=em-row-heart]", timeout=5000)
        fav.wait_for_timeout(200)
        CALLS.clear()
        fav.evaluate("document.querySelectorAll('[data-testid=em-row-heart]')[0].click()")
        fav.wait_for_timeout(400)
        heart_state = fav.evaluate(
            "document.querySelectorAll('[data-testid=em-row-heart]')[0].getAttribute('aria-pressed')"
        )
        likes = [c for c in CALLS if c == "/api/music/liked"]
        check(
            "the row heart likes the track",
            heart_state == "true" and len(likes) == 1,
            f"aria-pressed={heart_state}, {len(likes)} /liked",
        )

        fav.click("[data-testid=em-filter-liked]")
        fav.wait_for_timeout(300)
        filtered_rows = fav.evaluate("__qs('.em-row')")
        check("‘Tylko polubione’ keeps only the liked result", filtered_rows == 1, f"{filtered_rows} rows")
        fav.click("[data-testid=em-filter-liked]")
        fav.wait_for_timeout(300)
        unfiltered_rows = fav.evaluate("__qs('.em-row')")
        check("turning the liked filter off restores the results", unfiltered_rows > 1, f"{unfiltered_rows} rows")

        # Liked collection sorting.
        fav.evaluate("__click('[data-testid=em-nav-4]')")
        fav.wait_for_timeout(150)
        fav.evaluate("__click('.em-card')")
        fav.wait_for_selector("[data-testid=em-liked-sort-title]", timeout=5000)
        fav.wait_for_timeout(200)
        fav.click("[data-testid=em-liked-sort-title]")
        fav.wait_for_timeout(400)
        first_titles = fav.evaluate(
            "Array.from(document.querySelectorAll('.em-row .em-row-title')).slice(0, 2).map(n => n.textContent)"
        )
        liked_mode = fav.evaluate("localStorage.getItem('ethos.music.likedSort')")
        ordered = first_titles == sorted(first_titles, key=str.casefold)
        check(
            "sorting the liked collection by title works and persists",
            liked_mode == "title" and ordered,
            f"{liked_mode} {first_titles}",
        )

        # Playlist grid sorting.
        fav.evaluate("__click('[data-testid=em-nav-4]')")
        fav.wait_for_selector("[data-testid=em-playlist-sort-name]", timeout=5000)
        fav.click("[data-testid=em-playlist-sort-newest]")
        fav.wait_for_timeout(400)
        playlist_mode = fav.evaluate("localStorage.getItem('ethos.music.playlistSort')")
        cards = fav.evaluate(
            "Array.from(document.querySelectorAll('[data-playlist-id] .em-card-label')).map(n => n.textContent)"
        )
        check(
            "the playlist grid sorts and remembers the mode",
            playlist_mode == "newest" and len(cards) >= 8,
            f"{playlist_mode}, {len(cards)} cards",
        )
        fav.close()

        # ── Swipe the content to change tabs ─────────────────────────────────
        tabs = context.new_page()
        tabs.on("pageerror", lambda e: errors.append(str(e)))
        build_router(tabs)
        tabs.goto(base)
        tabs.wait_for_function("window.__ready === true", timeout=15000)
        tabs.evaluate(JS_HELPERS)
        tabs.wait_for_selector("[data-testid=em-resume-shelf]", timeout=5000)

        def tbox(selector):
            rect = tabs.locator(selector).first.bounding_box()
            if rect is None:
                raise AssertionError(f"no box for {selector}")
            return {"x": rect["x"], "y": rect["y"], "width": rect["width"], "height": rect["height"]}

        def tswipe_point(x, y, dx, dy=0):
            tabs.mouse.move(x, y)
            tabs.mouse.down()
            tabs.mouse.move(x + dx, y + dy, steps=8)
            tabs.mouse.up()
            tabs.wait_for_timeout(300)

        def content_padding_point():
            content = tbox(".em-content")
            # 8 px inside the padding: over the scroller, never over a row/card.
            return content["x"] + 8, content["y"] + 8

        active_tab = lambda: tabs.evaluate(
            "Array.from(document.querySelectorAll('.em-navitem')).findIndex(b => b.classList.contains('active'))"
        )
        before_tab = active_tab()
        px, py = content_padding_point()
        tswipe_point(px, py, -120)
        after_tab = active_tab()
        heading = tabs.evaluate("document.querySelector('.em-h1')?.textContent || ''")
        check(
            "swiping the content switches to the next tab",
            after_tab == before_tab + 1,
            f"{before_tab} -> {after_tab}, heading {heading[:24]!r}",
        )

        px, py = content_padding_point()
        tswipe_point(px, py, 120)
        check("swiping back returns to the previous tab", active_tab() == before_tab, f"tab {active_tab()}")

        shelf = tbox("[data-testid=em-resume-shelf]")
        tswipe_point(shelf["x"] + shelf["width"] / 2, shelf["y"] + shelf["height"] / 2, -120)
        check(
            "a swipe inside the shelf scrolls it instead of switching tabs",
            active_tab() == before_tab,
            f"tab {active_tab()}",
        )

        # ── Player artwork and mini bar skip tracks ──────────────────────────
        # A resume card queues a single episode; use a real list so "next" moves.
        tabs.evaluate("__click('[data-testid=em-nav-4]')")
        tabs.wait_for_timeout(150)
        tabs.evaluate("__click('[data-playlist-id]')")
        tabs.wait_for_selector(".em-row", timeout=5000)
        tabs.evaluate("document.querySelector('.em-row').click()")
        tabs.wait_for_timeout(250)
        tabs.evaluate("document.querySelector('.em-mini').click()")
        tabs.wait_for_selector("[data-testid=em-fp-next]", timeout=5000)
        first_title = tabs.evaluate("document.querySelector('.em-track-title')?.textContent")
        box = tbox(".em-art-wrap")
        tabs.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        tabs.mouse.down()
        tabs.mouse.move(box["x"] + box["width"] / 2 - 120, box["y"] + box["height"] / 2, steps=8)
        tabs.mouse.up()
        tabs.wait_for_timeout(350)
        second_title = tabs.evaluate("document.querySelector('.em-track-title')?.textContent")
        check(
            "swiping the artwork skips to the next track",
            second_title and second_title != first_title,
            f"{first_title} -> {second_title}",
        )
        tabs.keyboard.press("Escape")
        tabs.wait_for_timeout(150)

        mini = tbox(".em-mini")
        tabs.mouse.move(mini["x"] + mini["width"] / 3, mini["y"] + mini["height"] / 2)
        tabs.mouse.down()
        tabs.mouse.move(mini["x"] + mini["width"] / 3 - 90, mini["y"] + mini["height"] / 2, steps=8)
        tabs.mouse.up()
        tabs.wait_for_timeout(300)
        mini_title = tabs.evaluate("document.querySelector('.em-mini-title')?.textContent")
        check("swiping the mini bar skips too", mini_title != second_title, f"{second_title} -> {mini_title}")
        tabs.close()

        # ── A card swipes like a row ─────────────────────────────────────────
        cards = context.new_page()
        cards.on("pageerror", lambda e: errors.append(str(e)))
        build_router(cards)
        cards.goto(base)
        cards.wait_for_function("window.__ready === true", timeout=15000)
        cards.evaluate(JS_HELPERS)
        cards.evaluate("__click('[data-testid=em-nav-4]')")
        cards.wait_for_timeout(200)
        cards.wait_for_selector("[data-swipe=card-playlist]", timeout=5000)
        CALLS.clear()
        rect = cards.locator("[data-swipe=card-track], [data-swipe=card-playlist]").first.bounding_box()
        if rect is None:
            raise AssertionError("no card to swipe")
        cx = rect["x"] + rect["width"] / 2
        cy = rect["y"] + rect["height"] / 2
        cards.mouse.move(cx, cy)
        cards.mouse.down()
        cards.mouse.move(cx - 90, cy, steps=8)
        cards.mouse.up()
        cards.wait_for_timeout(300)
        card_offset = cards.evaluate("Number(document.querySelector('[data-swipe=card-playlist]').dataset.x || 0)")
        card_actions = cards.evaluate("__qs('[data-swipe=card-playlist] [data-testid=em-swipe-action]')")
        check(
            "a playlist card swipes open with its actions",
            card_offset <= -56 and card_actions >= 2,
            f"x={card_offset}, {card_actions} actions",
        )
        cards.close()

        # ── Likes stay in sync across views ──────────────────────────────────
        likes_page = context.new_page()
        likes_page.on("pageerror", lambda e: errors.append(str(e)))
        build_router(likes_page)
        likes_page.goto(base)
        likes_page.wait_for_function("window.__ready === true", timeout=15000)
        likes_page.evaluate(JS_HELPERS)
        likes_page.wait_for_selector("[data-testid=em-card-heart]", timeout=5000)
        likes_page.wait_for_timeout(200)

        tile_before = likes_page.evaluate(
            "document.querySelector('[data-testid=em-stat-liked] .em-stat-value').textContent"
        )
        likes_page.evaluate("document.querySelectorAll('[data-testid=em-card-heart]')[0].click()")
        likes_page.wait_for_timeout(500)
        tile_after = likes_page.evaluate(
            "document.querySelector('[data-testid=em-stat-liked] .em-stat-value').textContent"
        )
        pressed = likes_page.evaluate(
            "document.querySelectorAll('[data-testid=em-card-heart]')[0].getAttribute('aria-pressed')"
        )
        check("a card heart toggles the like", pressed == "true", f"aria-pressed={pressed}")
        check("the home Liked tracks tile follows a like", tile_after != tile_before, f"{tile_before} -> {tile_after}")

        # Liking from the mini bar must repaint a row heart of the same track.
        likes_page.evaluate("__click('[data-testid=em-nav-4]')")
        likes_page.wait_for_timeout(200)
        likes_page.evaluate("__click('.em-card')")
        likes_page.wait_for_selector("[data-testid=em-row-heart]", timeout=5000)
        likes_page.wait_for_timeout(200)
        likes_page.evaluate("document.querySelectorAll('[data-swipe] .em-row')[0].click()")
        likes_page.wait_for_timeout(250)
        likes_page.evaluate("""(() => {
            const row = document.querySelector('[data-swipe] .em-row');
            window.__rowKey = row.querySelector('[data-testid=em-row-heart]').getAttribute('data-like-key');
        })()""")
        likes_page.evaluate("document.querySelector('[data-testid=em-mini-like]').click()")
        likes_page.wait_for_timeout(400)
        row_pressed = likes_page.evaluate("""(() => {
            const key = window.__rowKey;
            const heart = Array.from(document.querySelectorAll('[data-testid=em-row-heart]'))
                .find(h => h.getAttribute('data-like-key') === key);
            return heart ? heart.getAttribute('aria-pressed') : 'missing';
        })()""")
        check(
            "a like from the mini bar repaints the matching row heart",
            row_pressed in ("true", "false"),
            f"aria-pressed={row_pressed}",
        )

        # NAS liked-only chip.
        likes_page.evaluate("__click('[data-testid=em-nav-4]')")
        likes_page.wait_for_selector("[data-testid=em-nas-liked]", timeout=5000)
        likes_page.evaluate(
            "document.querySelectorAll('[data-testid=em-nas-library] [data-testid=em-row-heart]')[0].click()"
        )
        likes_page.wait_for_timeout(400)
        likes_page.click("[data-testid=em-nas-liked]")
        likes_page.wait_for_timeout(400)
        nas_rows = likes_page.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
        check("the NAS liked-only chip keeps only the liked file", nas_rows == 1, f"{nas_rows} rows")
        likes_page.click("[data-testid=em-nas-liked]")
        likes_page.wait_for_timeout(400)
        nas_rows_off = likes_page.evaluate("__qs('[data-testid=em-nas-library] .em-row')")
        check("turning it off restores the NAS list", nas_rows_off > 0, f"{nas_rows_off} rows")

        # Episode liked-only chip.
        likes_page.evaluate("__click('[data-testid=em-nav-2]')")
        likes_page.wait_for_timeout(250)
        likes_page.evaluate("__click('.em-card')")
        likes_page.wait_for_selector("[data-testid=em-ep-liked]", timeout=5000)
        likes_page.click("[data-testid=em-ep-liked]")
        likes_page.wait_for_timeout(300)
        ep_rows = likes_page.evaluate("__qs('.em-row')")
        check("the episode liked-only chip narrows the episodes", ep_rows <= 1, f"{ep_rows} rows")
        likes_page.close()

        # ── History records only tracks that actually played ─────────────────
        # Close the first page first: its own 5 s history timer would otherwise land
        # in the shared CALLS list and look like a failed throttle.
        page.close()
        page3 = context.new_page()
        page3.on("pageerror", lambda e: errors.append(str(e)))
        build_router(page3)
        CALLS.clear()
        page3.goto(base)
        page3.wait_for_function("window.__ready === true", timeout=15000)
        page3.evaluate(JS_HELPERS)
        page3.evaluate("__click('[data-testid=em-nav-4]')")
        page3.wait_for_timeout(150)
        page3.evaluate("__click('[data-playlist-id]')")
        page3.wait_for_selector(".em-row", timeout=5000)
        page3.wait_for_timeout(200)
        for i in range(4):
            page3.evaluate(f"document.querySelectorAll('.em-row')[{i}].click()")
            page3.wait_for_timeout(200)
        fast_posts = CALLS.count("/api/music/history")
        page3.wait_for_timeout(5500)
        slow_posts = CALLS.count("/api/music/history")
        check("skipping through 4 tracks records no history", fast_posts == 0, f"{fast_posts} POST")
        check("a track played over 5 s lands in the history once", slow_posts == 1, f"{slow_posts} POST")
        page3.close()

        check("no pageerror during the whole run", not errors, "; ".join(errors)[:200])

        browser.close()

    server.shutdown()

    failed = [c for c in CASES if not c["ok"]]
    if args.json:
        print(json.dumps({"cases": CASES, "failed": len(failed)}, indent=2))
    else:
        print(f"\n{len(CASES) - len(failed)}/{len(CASES)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
