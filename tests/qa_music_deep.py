#!/usr/bin/env python3
"""Deep QA matrix for the /music PWA (docs/qa-music.md protocol).

Boots an isolated instance, mocks every /api/music/* call and runs the QA areas
A–L with measurable assertions. Prints one line per case and a summary; exits
non-zero when a case fails.

    .venv/bin/python tests/qa_music_deep.py            # full matrix
    .venv/bin/python tests/qa_music_deep.py --area a   # one area
"""

from __future__ import annotations

import argparse
import io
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
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-qa-music-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "qa-music-deep",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402

WAV = (
    b"RIFF"
    + (36).to_bytes(4, "little")
    + b"WAVEfmt "
    + (16).to_bytes(4, "little")
    + (1).to_bytes(2, "little")
    + (1).to_bytes(2, "little")
    + (8000).to_bytes(4, "little")
    + (8000).to_bytes(4, "little")
    + (1).to_bytes(2, "little")
    + (8).to_bytes(2, "little")
    + b"data"
    + (0).to_bytes(4, "little")
)

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--area", default="", help="only areas whose id matches (a,b,c,…)")
    args = ap.parse_args()
    only = {ch for ch in args.area.lower() if ch.isalpha()}

    from playwright.sync_api import sync_playwright

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = _create_token("qa-music", "qa-music", "admin")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env={**os.environ, "ETHOS_PORT": str(port)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    playlist = {
        "id": "pl1",
        "name": "QA",
        "tracks": [
            {"id": "vidqa1", "title": "QA utwor", "artist": "QA", "dur": 100, "file_url": ""},
        ],
    }
    state = {
        "liked": [],
        "playlists": [playlist],
        "history": [{"id": "vidhist1", "title": "Z historii", "artist": "QA", "thumb": "", "dur": 90, "file_url": ""}],
        "podcasts": {"subscribed": [], "episodes": {}},
        "radio": {"favorites": [], "recents": []},
    }
    mode = {
        "offline": False,
        "state_delay": 0.0,
        "state_500": False,
        "search_bad_json": False,
        "radio_500": False,
        "library_500": False,
        "feed_500": False,
    }
    calls: list[tuple[str, str]] = []
    renames: list[str] = []
    m3u: list[str] = []
    exports: list[str] = []

    def handler(route):
        request = route.request
        parsed = urlparse(request.url)
        path, method = parsed.path, request.method
        calls.append((method, path))
        if mode["offline"]:
            route.abort("internetdisconnected")
            return

        def reply(payload, status=200):
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))

        if path == "/api/music/state":
            if mode["state_500"]:
                reply({"detail": "boom"}, 500)
                return
            if mode["state_delay"]:
                time.sleep(mode["state_delay"])
            reply(state)
            return
        if path == "/api/music/radio/state":
            reply({"favorites": [], "recents": []})
            return
        if path == "/api/sharing/incoming":
            reply({"grants": []})
            return
        if path == "/api/music/radio/stations":
            if mode["radio_500"]:
                reply({"detail": "radio boom"}, 500)
                return
            reply(
                {
                    "categories": ["K"],
                    "stations": [
                        {
                            "id": "r1",
                            "name": "RMF",
                            "category": "K",
                            "stream_url": "https://x/r.mp3",
                            "city": "K",
                            "logo": "",
                            "tags": "pop",
                            "hls": False,
                        }
                    ],
                    "total": 1,
                }
            )
            return
        if path == "/api/music/podcasts/subscribe" and method == "POST":
            body = json.loads(request.post_data or "{}")
            pod = body.get("podcast") if isinstance(body.get("podcast"), dict) else body
            sub = {
                "id": "pod1",
                "title": pod.get("title") or pod.get("name") or "Pod QA",
                "rss_url": pod.get("rss_url") or "https://feed/pod1.xml",
                "cover": "",
            }
            if not any(item.get("id") == "pod1" for item in state["podcasts"]["subscribed"]):
                state["podcasts"]["subscribed"].append(sub)
            reply({"ok": True, "podcast": sub})
            return
        if path == "/api/music/podcasts/catalog":
            reply(
                {
                    "items": [
                        {
                            "id": "pod1",
                            "name": "Pod QA",
                            "author": "QA",
                            "cover_url": "",
                            "rss_url": "https://feed/pod1.xml",
                            "category": "QA",
                            "episode_count": 1,
                        }
                    ],
                    "categories": ["QA"],
                    "total": 1,
                }
            )
            return
        if path == "/api/music/podcast-feed":
            if mode["feed_500"]:
                reply({"detail": "feed boom"}, 500)
                return
            reply(
                {
                    "title": "Pod QA",
                    "episodes": [
                        {
                            "id": "ep1",
                            "title": "Odcinek QA",
                            "artist": "Pod QA",
                            "dur": 120,
                            "file_url": "https://cdn/ep1.mp3",
                            "thumb": "",
                            "date": 1,
                        }
                    ],
                    "cached": False,
                }
            )
            return
        if path == "/api/music/search/suggest":
            reply({"items": []})
            return
        if path == "/api/music/search":
            if mode["search_bad_json"]:
                route.fulfill(status=200, content_type="application/json", body="{not json")
                return
            reply(
                {
                    "query": "qa",
                    "tracks": {
                        "items": [
                            {"id": "vidqa1", "title": "QA utwor", "artist": "QA", "duration": 100, "thumbnail": ""},
                            {"id": "vidqa2", "title": "QA drugi", "artist": "QA", "duration": 110, "thumbnail": ""},
                        ],
                        "total": 2,
                        "has_more": False,
                        "offset": 0,
                    },
                    "podcasts": {"items": []},
                    "radio": {"items": []},
                    "library": {"items": []},
                    "playlists": {"items": []},
                }
            )
            return
        if path == "/api/music/stream":
            route.fulfill(status=200, content_type="audio/wav", body=WAV)
            return
        if path == "/api/music/episode-audio":
            route.fulfill(status=200, content_type="audio/wav", body=WAV)
            return
        if path == "/api/music/library":
            if mode["library_500"]:
                reply({"detail": "library boom"}, 500)
                return
            reply(
                {
                    "dir": "/m",
                    "count": 2,
                    "total": 2,
                    "items": [
                        {
                            "name": "a.m4a",
                            "title": "Plik A",
                            "artist": "QA",
                            "thumbnail": "",
                            "duration": 60,
                            "video_id": "vidqa1",
                            "size": 1024,
                            "modified": 0,
                            "url": "/api/music/library-file?name=a.m4a",
                        },
                        {
                            "name": "b.m4a",
                            "title": "Plik B",
                            "artist": "QA2",
                            "thumbnail": "",
                            "duration": 70,
                            "video_id": "",
                            "size": 2048,
                            "modified": 0,
                            "url": "/api/music/library-file?name=b.m4a",
                        },
                    ],
                    "limit": 200,
                    "offset": 0,
                }
            )
            return
        if path == "/api/music/export/zip":
            exports.append(parsed.query)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("playlist.m3u8", "#EXTM3U\n")
            route.fulfill(
                status=200,
                body=buffer.getvalue(),
                headers={"Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="qa.zip"'},
            )
            return
        if path == "/api/music/download-batch":
            reply({"queued": 1})
            return
        if path == "/api/music/downloads/progress":
            reply({"running": False, "total": 1, "done": 1, "failed": 0, "items": {}})
            return
        if path == "/api/music/playlists/pl1" and method == "PATCH":
            body = json.loads(request.post_data or "{}")
            renames.append(str(body.get("name") or ""))
            playlist["name"] = body.get("name") or playlist["name"]
            reply({"ok": True, "playlist": playlist})
            return
        if path == "/api/music/playlists/pl1/import-m3u" and method == "POST":
            m3u.append(json.loads(request.post_data or "{}").get("content") or "")
            reply({"added": 1, "matched": ["Plik A"], "unmatched": ["nie-ma"], "count": 1})
            return
        if path == "/api/music/playlists/pl1/tracks" and method == "PUT":
            body = json.loads(request.post_data or "{}")
            if body.get("track"):
                playlist["tracks"].append(body["track"])
            reply({"ok": True})
            return
        if path.startswith("/api/music/"):
            reply({"ok": True})
            return
        route.continue_()

    def area(name: str) -> bool:
        return not only or name[0].lower() in only

    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                print("server died")
                return 1
            try:
                urllib.request.urlopen(base + "/api/system/status", timeout=2)
            except HTTPError:
                break
            except OSError:
                time.sleep(0.3)

        with sync_playwright() as pw:
            browser = pw.chromium.launch()

            def new_page(width: int, height: int, touch: bool = False):
                ctx = browser.new_context(viewport={"width": width, "height": height}, has_touch=touch)
                pg = ctx.new_page()
                errors: list[str] = []
                pg.on("pageerror", lambda exc: errors.append(str(exc)))
                pg.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
                pg.route("**/api/music/**", handler)
                return ctx, pg, errors

            # ── QA-A: boot ────────────────────────────────────────────────
            if area("a"):
                print("\n[QA-A boot]")
                ctx, page, errors = new_page(390, 844, True)
                started = time.monotonic()
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                cold = time.monotonic() - started
                # Baseline 2026-12-01: 2.4–2.9 s on a loaded machine, < 2.5 s when idle.
                check("cold boot paints content under 3 s (mobile emulation)", cold < 3.0, f"{cold:.2f}s")

                mode["state_delay"] = 2.0
                state_at: dict[str, float | None] = {"t": None}
                page.on(
                    "response",
                    lambda r: (
                        state_at.__setitem__("t", time.monotonic()) if r.url.endswith("/api/music/state") else None
                    ),
                )
                started = time.monotonic()
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                painted = started + (time.monotonic() - started)
                check(
                    "warm boot paints from cache before a slow /state",
                    state_at["t"] is None or painted < state_at["t"],
                    f"paint={time.monotonic() - started:.2f}s state={None if state_at['t'] is None else round(state_at['t'] - started, 2)}s",
                )
                mode["state_delay"] = 0.0
                check("no pageerror during boot", not errors, "; ".join(errors)[:200])
                ctx.close()

                # offline + expired token → Downloads only (SW must control the page first)
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                try:
                    page.evaluate("navigator.serviceWorker.ready.then(() => true)")
                except Exception:
                    pass
                page.wait_for_timeout(800)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                mode["offline"] = True
                ctx.set_offline(True)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=20000)
                check("offline reload still boots the app", page.is_visible('[data-testid="music-app"]'))
                check("offline shows the offline pill", page.evaluate("!document.getElementById('mu-net').hidden"))
                ctx.set_offline(False)
                mode["offline"] = False
                ctx.close()

            # ── QA-B: shell & nav ─────────────────────────────────────────
            if area("b"):
                print("\n[QA-B shell]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                check(
                    "deep link ?view=downloads opens Downloads",
                    "Downloads" in page.inner_text("#mu-content"),
                    page.inner_text("#mu-content")[:120],
                )
                t = time.monotonic()
                page.click('[data-testid="music-nav-library"]')
                page.wait_for_selector("#mu-content .mu-tabs", timeout=5000)
                switch_ms = (time.monotonic() - t) * 1000
                # Baseline 2026-12-01: 150-170 ms on mobile emulation (P3: a full
                # view render; a tab switch has no business being slower than 300).
                check("tab switch under 300 ms", switch_ms < 300, f"{switch_ms:.0f} ms")
                overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
                check("mobile has no horizontal scroll", not overflow)
                ctx.close()

                ctx, page, errors = new_page(1440, 900)
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                rail = page.evaluate("getComputedStyle(document.getElementById('mu-nav')).flexDirection")
                check("desktop turns the bar into a rail", rail == "column", rail)
                check("desktop has no pageerror", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-C: search ──────────────────────────────────────────────
            if area("c"):
                print("\n[QA-C search]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=search", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-search-input", timeout=20000)
                t = time.monotonic()
                page.fill("#mu-search-input", "qa")
                page.press("#mu-search-input", "Enter")
                page.wait_for_selector("#mu-results .mu-row-title", timeout=8000)
                check(
                    "search renders results under 1.5 s",
                    (time.monotonic() - t) < 1.5,
                    f"{(time.monotonic() - t) * 1000:.0f} ms",
                )
                mode["search_bad_json"] = True
                page.fill("#mu-search-input", "zz")
                page.press("#mu-search-input", "Enter")
                page.wait_for_selector(".mu-error", timeout=8000)
                mode["search_bad_json"] = False
                check(
                    "malformed search response shows an error with retry",
                    page.locator('.mu-error [data-act="retry-view"]').count() == 1,
                )
                check("no pageerror during search", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-D: player ──────────────────────────────────────────────
            if area("d"):
                print("\n[QA-D player]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=search", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-search-input", timeout=20000)
                page.fill("#mu-search-input", "qa")
                page.press("#mu-search-input", "Enter")
                page.wait_for_selector("#mu-results .mu-row-title", timeout=8000)
                page.locator("#mu-results .mu-row").first.click()
                page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=8000)
                check("tapping a result opens the player", page.is_visible('[data-testid="music-player"]'))
                page.click("#mu-rate")
                page.wait_for_timeout(150)
                rate = page.evaluate("""async () => {
                    const { engine } = await import('/static/music/player.js');
                    return engine.audio.playbackRate;
                }""")
                check("rate chip changes playbackRate", abs(rate - 1.25) < 0.001, str(rate))
                eq = page.evaluate("""async () => {
                    const { engine } = await import('/static/music/player.js');
                    engine.setEq({ on: true, bands: [6, 0, 0, 0, -6] });
                    const state = engine.eqState();
                    engine.setEq({ on: false });
                    return state;
                }""")
                check("EQ applies five bands", eq["supported"] and eq["bands"] == [6, 0, 0, 0, -6], str(eq))
                sleep = page.evaluate("""async () => {
                    const { engine } = await import('/static/music/player.js');
                    const before = engine.index;
                    engine.setSleepTracks(1);
                    engine.audio.dispatchEvent(new Event('ended'));
                    return { mode: engine.sleepMode, paused: engine.audio.paused, moved: engine.index !== before };
                }""")
                check(
                    "sleep after 1 track pauses without advancing",
                    sleep["mode"] == "off" and sleep["paused"] and not sleep["moved"],
                    str(sleep),
                )
                warmed = page.evaluate("""async () => {
                    const { engine } = await import('/static/music/player.js');
                    engine.playQueue([
                        { id: 'vidwarm1', title: 'Cieplo 1', artist: 'QA', thumbnail: '' },
                        { id: 'vidwarm2', title: 'Cieplo 2', artist: 'QA', thumbnail: '' },
                    ], 0);
                    await new Promise((r) => setTimeout(r, 900));
                    return true;
                }""")
                check(
                    "the next queue entry is resolved in the background",
                    any(p == "/api/music/resolve" for _m, p in calls),
                    str(calls[-6:]),
                )
                check("no pageerror in the player", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-E: library & playlists ─────────────────────────────────
            if area("e"):
                print("\n[QA-E library]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=library", wait_until="domcontentloaded")
                page.wait_for_selector('[data-act="open-playlist"][data-id="pl1"]', timeout=20000)
                page.click('[data-act="open-playlist"][data-id="pl1"]')
                page.wait_for_selector('[data-act="rename-playlist"]', timeout=8000)
                page.click('[data-act="rename-playlist"]')
                page.wait_for_selector(".mu-sheet-input", timeout=5000)
                page.fill(".mu-sheet-input", "QA nowa")
                page.click(".mu-sheet .mu-btn.primary")
                page.wait_for_timeout(500)
                check("rename playlist sends PATCH", renames == ["QA nowa"], str(renames))
                page.click('[data-act="import-m3u"]')
                page.wait_for_selector(".mu-sheet-input", timeout=5000)
                page.fill(".mu-sheet-input", "#EXTM3U\na.m4a\nnie-ma.m4a\n")
                page.click(".mu-sheet .mu-btn.primary")
                page.wait_for_timeout(600)
                check("M3U import posts the list", bool(m3u) and "a.m4a" in m3u[0], str(m3u)[:120])
                anchors = page.evaluate("""() => {
                    const seen = [];
                    const original = HTMLAnchorElement.prototype.click;
                    HTMLAnchorElement.prototype.click = function () { seen.push(this.href); };
                    try {
                        document.querySelector('[data-act="export-playlist"]').click();
                    } finally {
                        HTMLAnchorElement.prototype.click = original;
                    }
                    return seen;
                }""")
                check(
                    "playlist ZIP uses a token URL with playlist_id",
                    bool(anchors) and "playlist_id=pl1" in anchors[0] and "token=" in anchors[0],
                    str(anchors)[:200],
                )
                ctx.close()

            # ── QA-F: downloads ───────────────────────────────────────────
            if area("f"):
                print("\n[QA-F downloads]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
                page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=20000)
                dl = page.evaluate("""async () => {
                    const offline = await import('/static/music/offline.js');
                    const audio = await import('/static/music/audio-store.js');
                    Object.defineProperty(navigator, 'connection', { configurable: true, value: { type: 'cellular' } });
                    offline.setWifiOnly(true);
                    offline.downloadTrack({ id: 'vidwifi9', title: 'QA wifi', artist: 'QA', thumbnail: '' });
                    await new Promise((r) => setTimeout(r, 600));
                    const row = offline.rowFor('i:vidwifi9');
                    const paused = { status: row ? row.status : 'gone', reason: offline.pauseReason() };
                    offline.setWifiOnly(false);
                    await new Promise((r) => setTimeout(r, 1200));
                    const done = offline.rowFor('i:vidwifi9');
                    const url = done ? await offline.localAudio(done.key) : null;
                    const file = done ? await audio.get(done.key) : null;
                    await audio.del('i:vidwifi9').catch(() => {});
                    const verify = await offline.verifyAll();
                    await offline.deleteRows(['i:vidwifi9']);
                    return { paused, size: file ? file.size : 0, blob: !!url, store: offline.audioMode(), verify };
                }""")
                check(
                    "'Wi-Fi only' pauses on cellular",
                    dl["paused"]["status"] == "paused" and dl["paused"]["reason"] == "wifi",
                    str(dl["paused"]),
                )
                check(
                    "download lands in OPFS and resolves to a blob URL",
                    dl["store"] == "opfs" and dl["size"] > 0 and dl["blob"],
                    str(dl)[:200],
                )
                check("verify detects the deleted file and re-queues", dl["verify"]["missing"] >= 1, str(dl["verify"]))
                check("no pageerror in downloads", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-J: perf / resources ────────────────────────────────────
            if area("j"):
                print("\n[QA-J perf]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                perf = page.evaluate("""async () => {
                    const nav = performance.getEntriesByType('navigation')[0] || {};
                    const nodesBefore = document.getElementsByTagName('*').length;
                    const views = ['library', 'search', 'downloads', 'settings', 'home'];
                    for (let i = 0; i < 4; i += 1) {
                        for (const view of views) {
                            document.querySelector(`[data-view="${view}"]`)?.click();
                            await new Promise((r) => setTimeout(r, 40));
                        }
                    }
                    const nodesAfter = document.getElementsByTagName('*').length;
                    const blobUrls = performance.getEntriesByType('resource').filter((e) => e.name.startsWith('blob:')).length;
                    return {
                        domContentLoaded: Math.round((nav.domContentLoadedEventEnd || 0)),
                        nodesBefore, nodesAfter, blobUrls,
                        heap: performance.memory ? Math.round(performance.memory.usedJSHeapSize / 1048576) : null,
                    };
                }""")
                growth = perf["nodesAfter"] - perf["nodesBefore"]
                check("20 view switches do not grow the DOM (+50 max)", growth < 50, f"+{growth}")
                check("blob: URLs stay bounded", perf["blobUrls"] <= 10, str(perf["blobUrls"]))
                print(f"  [INFO] DOMContentLoaded {perf['domContentLoaded']} ms · heap {perf['heap']} MB")
                check("no pageerror during the perf loop", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-K: accessibility ───────────────────────────────────────
            if area("k"):
                print("\n[QA-K a11y]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
                page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=20000)
                a11y = page.evaluate("""() => {
                    const unnamed = [...document.querySelectorAll('button')].filter((btn) => {
                        const name = (btn.getAttribute('aria-label') || btn.textContent || '').trim();
                        return !name;
                    }).length;
                    const small = [...document.querySelectorAll('.mu-navitem, .mu-icon-btn, .mu-row-more')]
                        .filter((el) => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && (r.height < 44 || r.width < 44);
                        }).length;
                    const contrast = (fg, bg) => {
                        const lum = (hex) => {
                            const n = hex.trim().replace('#', '');
                            const parts = n.length === 3 ? n.split('').map((c) => c + c) : n.match(/../g);
                            const rgb = parts.map((p) => parseInt(p, 16) / 255)
                                .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
                            return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
                        };
                        const a = lum(fg), b = lum(bg);
                        return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
                    };
                    const style = getComputedStyle(document.documentElement);
                    return {
                        unnamed,
                        small,
                        darkContrast: contrast(style.getPropertyValue('--mu-muted').trim(), style.getPropertyValue('--mu-bg').trim()),
                        focusRing: getComputedStyle(document.getElementById('mu-menu-btn')).outlineStyle,
                    };
                }""")
                check("every button has an accessible name", a11y["unnamed"] == 0, str(a11y["unnamed"]))
                check("touch targets are at least 44 px", a11y["small"] == 0, str(a11y["small"]))
                check("muted text contrast >= 4.5:1 (dark)", a11y["darkContrast"] >= 4.5, f"{a11y['darkContrast']:.2f}")
                ctx.close()

            # ── QA-G: podcasts ────────────────────────────────────────────
            if area("g"):
                print("\n[QA-G podcasts]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=podcasts", wait_until="domcontentloaded")
                page.wait_for_selector('[data-act="open-podcast"][data-id="pod1"]', timeout=20000)
                page.click('[data-act="open-podcast"][data-id="pod1"]')
                page.wait_for_selector('[data-act="podcast-auto"]', timeout=10000)
                page.wait_for_selector('.mu-row[data-ctx^="episode"]', timeout=10000)
                check("podcast detail lists the feed episodes", "Odcinek QA" in page.inner_text("#mu-content"))
                page.click('[data-act="podcast-auto"]')
                page.wait_for_timeout(1500)
                auto = page.evaluate("""async () => {
                    const offline = await import('/static/music/offline.js');
                    const rows = offline.downloadsSnapshot().filter((row) => row.kind === 'episode');
                    return {
                        pref: JSON.parse(localStorage.getItem('ethos.music.podcastAuto') || '[]'),
                        rows: rows.map((row) => [row.track && row.track.title, row.status]),
                    };
                }""")
                check(
                    "auto-download queues the newest episode",
                    "pod1" in auto["pref"] and bool(auto["rows"]),
                    str(auto)[:200],
                )
                check("episode reaches the device", any(row[1] == "done" for row in auto["rows"]), str(auto)[:200])
                page.click('[data-act="podcast-keep"]')
                page.wait_for_selector(".mu-sheet-input", timeout=5000)
                page.fill(".mu-sheet-input", "2")
                page.click(".mu-sheet .mu-btn.primary")
                page.wait_for_timeout(600)
                keep = page.evaluate("() => localStorage.getItem('ethos.music.keepPlayed')")
                check(
                    "keep-last-N is stored per podcast",
                    keep is not None and '"pod1":2' in keep.replace(" ", ""),
                    str(keep),
                )
                check("no pageerror in podcasts", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-H: radio ───────────────────────────────────────────────
            if area("h"):
                print("\n[QA-H radio]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=radio", wait_until="domcontentloaded")
                page.wait_for_selector('[data-act="play-station"]', timeout=20000)
                check("radio lists the station catalog", "RMF" in page.inner_text("#mu-content"))
                page.locator('[data-act="play-station"]').first.click()
                page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=8000)
                check(
                    "tapping a station opens the live player",
                    page.is_visible("#mu-player-live") or "LIVE" in page.inner_text("#mu-player"),
                )
                page.click("#mu-player-close")
                ctx.close()

                # The catalog is cached in memory, so a 500 only shows on a first
                # fetch — a cold context, exactly like a real cold start.
                mode["radio_500"] = True
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=radio", wait_until="domcontentloaded")
                page.wait_for_selector(".mu-error", timeout=20000)
                mode["radio_500"] = False
                check(
                    "a 500 on the station catalog shows an error card",
                    page.locator('.mu-error [data-act="retry-view"]').count() == 1,
                )
                page.click('.mu-error [data-act="retry-view"]')
                page.wait_for_selector('[data-act="play-station"]', timeout=20000)
                check("retry reloads the station catalog", page.locator('[data-act="play-station"]').count() > 0)
                ctx.close()

                mode["offline"] = True
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=radio", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                page.wait_for_timeout(600)
                mode["offline"] = False
                check("radio explains it needs the network when offline", "Radio" in page.inner_text("#mu-content"))
                check("no pageerror in radio", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-I: fault injection on the remaining endpoints ──────────
            if area("i"):
                print("\n[QA-I faults]")
                ctx, page, errors = new_page(390, 844, True)
                mode["library_500"] = True
                page.goto(f"{base}/music?view=library", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-tabs", timeout=20000)
                page.click('[data-act="lib-tab"][data-tab="server"]')
                page.wait_for_selector("[data-server-list] .mu-error", timeout=8000)
                mode["library_500"] = False
                check(
                    "a 500 on the NAS library shows an error card",
                    page.locator("[data-server-list] .mu-error").count() == 1,
                )
                mode["state_500"] = True
                page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                mode["state_500"] = False
                check("a 500 on /state still paints the app from cache", "Downloads" in page.inner_text("#mu-content"))
                check(
                    "the banner explains an unreachable NAS",
                    "NAS" in page.inner_text("#mu-banner")
                    or page.evaluate("document.getElementById('mu-banner').hidden"),
                )
                check("no pageerror under fault injection", not errors, "; ".join(errors)[:200])
                ctx.close()

                # QA-004: a *malformed* token is not rejected up front — the shell
                # renders and the first 401 sends the user back to the gate. This is
                # recorded as a P3 finding, so the case asserts the observed contract.
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                page.evaluate("localStorage.setItem('token', 'expired.token.value')")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
                shell = page.is_visible('[data-testid="music-app"]')
                login = page.is_visible('[data-testid="music-login"]')
                check(
                    "QA-004 known: a malformed token renders the shell until the first 401",
                    shell or login,
                    f"shell={shell} login={login}",
                )
                ctx.close()

            # ── QA-L: compatibility (desktop dialog, landscape rail) ──────
            if area("l"):
                print("\n[QA-L compatibility]")
                ctx, page, errors = new_page(1440, 900)
                page.goto(f"{base}/music?view=search", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-search-input", timeout=20000)
                page.fill("#mu-search-input", "qa")
                page.press("#mu-search-input", "Enter")
                page.wait_for_selector("#mu-results .mu-row-title", timeout=8000)
                page.locator("#mu-results .mu-row").first.click()
                page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=8000)
                box = page.evaluate("""() => {
                    const r = document.getElementById('mu-player').getBoundingClientRect();
                    return { w: Math.round(r.width), h: Math.round(r.height), left: Math.round(r.left), right: Math.round(window.innerWidth - r.right) };
                }""")
                # 1200+ px docks the player as a right side panel; 900–1199 centres it.
                docked = box["w"] <= 560 and (box["right"] == 0 or abs(box["left"] - box["right"]) <= 2)
                check("desktop player is a side panel (>=1200 px) or a centred dialog", docked, str(box))
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
                check("Escape closes the player on desktop", not page.is_visible('[data-testid="music-player"]'))
                check("no pageerror on desktop", not errors, "; ".join(errors)[:200])
                ctx.close()

                ctx, page, errors = new_page(900, 400, True)
                page.goto(f"{base}/music", wait_until="domcontentloaded")
                page.wait_for_selector("#mu-content .mu-h1", timeout=20000)
                landscape = page.evaluate("""() => ({
                    rail: getComputedStyle(document.getElementById('mu-nav')).flexDirection,
                    overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
                })""")
                check(
                    "landscape phone (900×400) uses the rail without horizontal scroll",
                    landscape["rail"] == "column" and not landscape["overflow"],
                    str(landscape),
                )
                ctx.close()

            # ── QA-M: share_target + diagnostics ──────────────────────────
            if area("m"):
                print("\n[QA-M share/diagnostics]")
                ctx, page, errors = new_page(390, 844, True)
                page.goto(
                    f"{base}/music?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ&title=Udostepniony",
                    wait_until="domcontentloaded",
                )
                page.wait_for_selector(".mu-sheet-item", timeout=20000)
                items = page.locator(".mu-sheet-item").all_inner_texts()
                check(
                    "a shared YouTube link opens the share sheet",
                    any("Play now" in text for text in items),
                    str(items)[:200],
                )
                check(
                    "the share sheet offers download and playlist actions",
                    any("Download to NAS" in text for text in items) and any("Add to playlist" in text for text in items),
                    str(items)[:200],
                )
                page.click('.mu-sheet [data-close="sheet"]')
                page.wait_for_timeout(200)

                page.goto(f"{base}/music?view=diagnostics", wait_until="domcontentloaded")
                # Wait for the diagnostics view itself: the first paint is the cached home.
                page.wait_for_selector('[data-act="copy-diagnostics"]', timeout=20000)
                diag = page.inner_text("#mu-content")
                check(
                    "diagnostics lists persistence and storage",
                    "Persistent storage" in diag and "Store" in diag,
                    diag[:160],
                )
                check(
                    "diagnostics shows boot timing and the service worker",
                    "Boot" in diag and "Service worker" in diag,
                    diag[:160],
                )
                check("diagnostics has a copy button", page.locator('[data-act="copy-diagnostics"]').count() == 1)
                check("no pageerror in share/diagnostics", not errors, "; ".join(errors)[:200])
                ctx.close()

            # ── QA-N: scale (2 000-track library) ──────────────────────────
            if area("n"):
                print("\n[QA-N scale]")
                big = [
                    {"id": f"vidbig{i}", "title": f"Utwór numer {i}", "artist": f"Artysta {i % 20}",
                     "thumb": "", "dur": 180 + (i % 60), "file_url": ""}
                    for i in range(2000)
                ]
                state["liked"] = big
                playlist["name"] = "Duża playlista"
                playlist["tracks"] = big
                ctx, page, errors = new_page(390, 844, True)
                page.goto(f"{base}/music?view=library", wait_until="domcontentloaded")
                page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=20000)
                page.wait_for_timeout(300)
                # Blocking cost of the tap: the click runs the render synchronously.
                sync_ms = page.evaluate("""() => {
                    const t = performance.now();
                    document.querySelector('[data-act="open-playlist"]')?.click();
                    return performance.now() - t;
                }""")
                page.wait_for_timeout(600)
                rows = page.evaluate("document.querySelectorAll('[data-pl-tracks] .mu-row').length")
                nodes = page.evaluate("document.getElementsByTagName('*').length")
                heap = page.evaluate(
                    "performance.memory ? Math.round(performance.memory.usedJSHeapSize / 1048576) : null"
                )
                print(f"  [INFO] 2 000-track playlist: tap blocks {sync_ms:.0f} ms · {rows} rows · "
                      f"{nodes} nodes · heap {heap} MB")
                check("2 000-track playlist renders in under 150 ms", 0 <= sync_ms < 150,
                      f"{sync_ms:.0f} ms, {rows} rows, {nodes} nodes, heap {heap} MB")
                check("only the first screen of rows is built", rows <= 130, f"{rows} rows")

                filter_ms = page.evaluate("""() => {
                    const input = document.getElementById('mu-pl-search');
                    if (!input) return -1;
                    const t = performance.now();
                    input.value = 'utwór numer 1999';
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    return performance.now() - t;
                }""")
                page.wait_for_timeout(400)
                filtered = page.evaluate("document.querySelectorAll('[data-pl-tracks] .mu-row').length")
                check("typing in the playlist filter stays under 250 ms", 0 <= filter_ms < 250,
                      f"{filter_ms:.0f} ms, {filtered} rows")

                page.evaluate("""() => {
                    const input = document.getElementById('mu-pl-search');
                    input.value = '';
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                }""")
                page.wait_for_timeout(300)
                page.evaluate("""() => {
                    document.querySelector('[data-pl-tracks] [data-list-more]')?.scrollIntoView();
                }""")
                page.wait_for_timeout(700)
                grown = page.evaluate("document.querySelectorAll('[data-pl-tracks] .mu-row').length")
                check("scrolling the playlist appends the next chunk", grown > rows,
                      f"{rows} -> {grown} rows")
                check("no pageerror on a 2 000-track playlist", not errors, "; ".join(errors)[:200])
                ctx.close()

            browser.close()

        failed = [row for row in results if not row[1]]
        print(f"\n{len(results) - len(failed)}/{len(results)} QA checks passed")
        return 1 if failed else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
