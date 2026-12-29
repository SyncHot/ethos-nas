#!/usr/bin/env python3
"""EthOS Music PWA E2E (Playwright).

Boots an isolated instance, mocks every /api/music/* call in the browser and
verifies the phone player at /music: the login gate, search, adding a track to
a playlist (which mirrors it to the device), the offline reload and playback
from the IndexedDB copy, plus the installable manifest.

    .venv/bin/python tests/test_music_pwa.py

Playwright is optional — the test skips (exit 0) when it is not installed.
"""

from __future__ import annotations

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

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-music-pwa-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "music-pwa-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402
from ui_wait import wait_for_js  # noqa: E402

results: list[tuple[str, bool, str]] = []
BASE_URL = ""
TOKEN = ""

# A tiny WAV so the download has a real audio body to store.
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

# Same container plus padding, so a transfer can be cut mid-file (> 64 bytes).
BIG_WAV = WAV + b"\x00" * 2048


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def api(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    """Authenticated JSON call against the isolated instance (admin token)."""
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE_URL + path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            **({"Content-Type": "application/json"} if body else {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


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
    token = _create_token("music-pwa", "music-pwa", "admin")
    global BASE_URL, TOKEN
    BASE_URL, TOKEN = base, token

    playlist = {"id": "pl1", "name": "Test", "tracks": []}
    state = {
        "liked": [],
        "playlists": [playlist],
        "history": [],
        "podcasts": {"subscribed": [], "episodes": {}},
        "radio": {"favorites": [], "recents": []},
    }
    mode = {"offline": False}
    calls: list[tuple[str, str]] = []
    # The resume scenario: the first response for this track is cut short on
    # purpose, so the next request has to carry `Range: bytes=64-`.
    cut = {"left": 1, "ranges": []}
    # New-surface mocks: NAS library, batch download, queue→playlist, history.
    library_rows = [
        {
            "name": "aaa.m4a",
            "title": "Plik z NAS",
            "artist": "Test",
            "thumbnail": "",
            "duration": 120,
            "video_id": "vid12345678",
            "size": 1024,
            "modified": 0,
            "url": "/api/music/library-file?name=aaa.m4a",
        },
        {
            "name": "bbb.m4a",
            "title": "Drugi plik",
            "artist": "Test",
            "thumbnail": "",
            "duration": 60,
            "video_id": "",
            "size": 2048,
            "modified": 0,
            "url": "/api/music/library-file?name=bbb.m4a",
        },
    ]
    batch = {"requests": [], "left": 0}
    created = {"name": "", "tracks": []}
    reorder = {"keys": []}
    exports: list[str] = []
    history = {"count": 0, "tracks": []}
    fail = {"search": False}

    def handler(route):
        request = route.request
        parsed = urllib.parse.urlparse(request.url)
        path = parsed.path
        method = request.method
        calls.append((method, path))
        if mode["offline"]:
            route.abort("internetdisconnected")
            return

        def reply(payload, status=200):
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))

        if path == "/api/music/state" and method == "GET":
            reply(state)
            return
        if path == "/api/music/radio/state":
            reply({"favorites": [], "recents": ["r1"]})
            return
        if path == "/api/music/radio/stations":
            reply(
                {
                    "categories": ["Komercyjne"],
                    "stations": [
                        {
                            "id": "r1",
                            "name": "RMF",
                            "category": "Komercyjne",
                            "stream_url": "https://x/rmf.mp3",
                            "city": "Krakow",
                            "logo": "",
                            "tags": "pop",
                            "hls": False,
                        },
                    ],
                    "total": 1,
                }
            )
            return
        if path == "/api/sharing/incoming":
            reply({"grants": []})
            return
        if path == "/api/music/search" and fail["search"]:
            reply({"detail": "symulowany błąd wyszukiwania"}, status=500)
            return
        if path == "/api/music/library" and method == "GET":
            reply(
                {
                    "dir": "/music",
                    "count": len(library_rows),
                    "total": len(library_rows),
                    "items": library_rows,
                    "limit": 200,
                    "offset": 0,
                }
            )
            return
        if path == "/api/music/library-file":
            route.fulfill(status=200, content_type="audio/wav", body=WAV)
            return
        if path == "/api/music/download-batch" and method == "POST":
            batch["requests"].append(json.loads(request.post_data or "{}"))
            batch["left"] = 2
            reply({"queued": len(batch["requests"][-1].get("video_ids") or [])})
            return
        if path == "/api/music/downloads/progress":
            if batch["left"] > 0:
                batch["left"] -= 1
                reply({"running": True, "total": 1, "done": 0, "failed": 0, "items": {}})
            else:
                reply({"running": False, "total": 1, "done": 1, "failed": 0, "items": {}})
            return
        if path == "/api/music/playlists" and method == "POST":
            body = json.loads(request.post_data or "{}")
            created["name"] = body.get("name") or ""
            reply({"id": "plnew", "name": created["name"] or "Nowa playlista", "tracks": []})
            return
        if path == "/api/music/playlists/plnew/tracks" and method == "PUT":
            created["tracks"].append(json.loads(request.post_data or "{}").get("track"))
            reply({"added": True, "count": len(created["tracks"])})
            return
        if path == "/api/music/history" and method == "POST":
            history["count"] += 1
            history["tracks"].append(json.loads(request.post_data or "{}").get("track"))
            reply({"ok": True, "count": history["count"]})
            return
        if path == "/api/music/playlists/pl1/order" and method == "PATCH":
            body = json.loads(request.post_data or "{}")
            reorder["keys"] = body.get("keys") or []
            by_key = {f"{t.get('id', '')}|{t.get('title', '')}": t for t in playlist["tracks"]}
            ordered = [by_key[key] for key in reorder["keys"] if key in by_key]
            playlist["tracks"] = ordered + [t for t in playlist["tracks"] if t not in ordered]
            reply({"changed": True, "count": len(playlist["tracks"]), "playlist": playlist})
            return
        if path == "/api/music/podcast-feed":
            reply(
                {
                    "title": "Pod testowy",
                    "episodes": [
                        {
                            "id": "ep1",
                            "title": "Odcinek pierwszy",
                            "artist": "Pod testowy",
                            "dur": 120,
                            "file_url": "https://cdn.example.com/ep1.mp3",
                            "thumb": "",
                            "date": 1,
                        },
                    ],
                    "cached": False,
                }
            )
            return
        if path == "/api/music/episode-audio":
            route.fulfill(status=200, content_type="audio/wav", body=WAV)
            return
        if path == "/api/music/podcasts/catalog":
            reply(
                {
                    "items": [
                        {
                            "id": "pod1",
                            "name": "Pod testowy",
                            "author": "Test",
                            "cover_url": "",
                            "rss_url": "https://feed.example.com/pod1.xml",
                            "category": "Test",
                            "episode_count": 1,
                        }
                    ],
                    "categories": ["Test"],
                    "total": 1,
                }
            )
            return
        if path == "/api/music/export/zip" and method == "GET":
            exports.append(parsed.query)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("playlist.m3u8", "#EXTM3U\n")
            route.fulfill(
                status=200,
                body=buffer.getvalue(),
                headers={
                    "Content-Type": "application/zip",
                    "Content-Disposition": 'attachment; filename="ethos-music-test.zip"',
                },
            )
            return
        if path == "/api/music/search/suggest":
            reply({"items": []})
            return
        if path == "/api/music/search":
            offset = int((urllib.parse.parse_qs(parsed.query).get("offset") or ["0"])[0])
            if offset == 0:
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
                                {
                                    "id": "vid87654321",
                                    "title": "Polubiony utwór",
                                    "artist": "Test Artysta",
                                    "duration": 200,
                                    "thumbnail": "",
                                },
                            ],
                            "total": 3,
                            "has_more": True,
                            "offset": 0,
                        },
                        "podcasts": {"items": []},
                        "radio": {"items": []},
                        "library": {"items": []},
                        "playlists": {"items": []},
                    }
                )
            else:
                reply(
                    {
                        "query": "test",
                        "tracks": {
                            "items": [
                                {
                                    "id": "vid33333333",
                                    "title": "Trzeci wynik",
                                    "artist": "Test Artysta",
                                    "duration": 150,
                                    "thumbnail": "",
                                },
                            ],
                            "total": 3,
                            "has_more": False,
                            "offset": 2,
                        },
                        "podcasts": {"items": []},
                        "radio": {"items": []},
                        "library": {"items": []},
                        "playlists": {"items": []},
                    }
                )
            return
        if path == "/api/music/stream":
            video_id = (urllib.parse.parse_qs(parsed.query).get("video_id") or [""])[0]
            if video_id == "vid22222222":
                range_header = request.headers.get("range") or ""
                cut["ranges"].append(range_header)
                start = int(range_header.split("=")[1].split("-")[0]) if range_header else 0
                total = len(BIG_WAV)
                if cut["left"] > 0:
                    cut["left"] -= 1
                    part = BIG_WAV[start : start + 64]
                else:
                    part = BIG_WAV[start:]
                route.fulfill(
                    status=206,
                    body=part,
                    headers={
                        "Content-Type": "audio/wav",
                        "Content-Range": f"bytes {start}-{start + len(part) - 1}/{total}",
                        "Content-Length": str(len(part)),
                    },
                )
                return
            route.fulfill(status=200, content_type="audio/wav", body=WAV)
            return
        if path == "/api/music/history" and method == "POST":
            route.fulfill(status=204, body="")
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

    try:
        if not wait_for(f"{base}/api/system/status"):
            print("server did not start")
            return 1

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            errors: list[str] = []

            def _on_pageerror(exc):
                errors.append(str(exc))
                print(f"  [pageerror] {exc}")

            page.on("pageerror", _on_pageerror)

            # 1. public page, login gate without a token
            response = page.goto(f"{base}/music", wait_until="domcontentloaded")
            check(
                "/music is served without a token",
                response is not None and response.status == 200,
                str(response.status if response else "no response"),
            )
            page.wait_for_selector('[data-testid="music-login"]', state="visible", timeout=8000)
            check("login card is shown without a token", page.is_visible('[data-testid="music-login"]'))
            check(
                "manifest is linked",
                page.get_attribute('link[rel="manifest"]', "href") == "/manifest-music.webmanifest",
            )

            # 1b. regression #263 — the login form must actually log in. The
            # submit handler used to be wired only inside startApp(), so on a
            # first visit the form fell back to a native GET: credentials in
            # the URL and no session. Mock /api/auth/login (no PAM user here)
            # and drive the real form.
            page.route(
                "**/api/auth/login",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"token": token}),
                ),
            )
            page.route("**/api/music/**", handler)
            page.evaluate("localStorage.setItem('ethos.music.offline.mirrorAck', '1');")
            page.fill("#mu-username", "music-pwa")
            page.fill("#mu-password", "definitely-wrong-but-mocked")
            page.click("#mu-login-submit")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=10000)
            check("form login enters the app (#263)", page.is_visible('[data-testid="music-app"]'))
            check(
                "form login keeps credentials out of the URL (#263)",
                "password=" not in page.url and "username=" not in page.url,
                page.url,
            )

            # 2. signed-in session (JWT injected like an existing desktop session)
            page.add_init_script(
                f"localStorage.setItem('token', {json.dumps(token)});"
                # An install that already agreed to mirroring: without this the
                # fresh-device gate (2.51.6) would ask instead of downloading.
                "localStorage.setItem('ethos.music.offline.mirrorAck', '1');"
            )
            page.route("**/api/music/**", handler)
            page.goto(f"{base}/music", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=10000)
            page.wait_for_selector(".mu-h1", timeout=8000)
            check("home renders for a signed-in account", page.is_visible(".mu-h1"))

            # service worker takes over (needed for the offline reload)
            page.evaluate("navigator.serviceWorker.ready.then(() => true)")
            page.wait_for_timeout(600)

            # 3. search → one mocked result
            page.click('[data-testid="music-nav-search"]')
            page.wait_for_selector("#mu-search-input", state="visible", timeout=8000)
            page.fill("#mu-search-input", "test")
            page.press("#mu-search-input", "Enter")
            # Scope to #mu-results: a bare .mu-row-title can also match home
            # rows while the search view is still painting (#263 flow loads
            # the app twice, which shifts the paint timing).
            wait_for_js(page, "() => document.querySelector('#mu-results')?.innerText?.includes('Testowy utwór')", timeout=8000)
            check(
                "search renders a track",
                "Testowy utwór" in page.inner_text("#mu-results"),
                f"url={page.url} results={page.inner_text('#mu-results')[:300]!r} rows={page.locator('.mu-row-title').count()}",
            )

            # 3b. tapping a result plays the whole result list, not one track
            page.wait_for_timeout(600)  # let a debounced re-search finish re-rendering
            page.locator(".mu-row[data-key]").first.click()
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=5000)
            page.click("#mu-queue-btn")
            check(
                "tapping a search result queues the whole list",
                page.locator("#mu-queue-list .mu-row").count() == 2,
                str(page.locator("#mu-queue-list .mu-row").count()),
            )
            page.click("#mu-queue-close")
            page.click("#mu-player-close")

            # 4. add to playlist → the playlist mirrors to the device
            page.click(".mu-row-more")
            page.get_by_role("button", name="Add to playlist").click()
            page.get_by_role("button", name="Test", exact=True).click()
            page.wait_for_timeout(300)
            check(
                "adding a track to a playlist is sent to the NAS",
                any(path == "/api/music/playlists/pl1/tracks" for _method, path in calls),
            )

            # 4b. the heart is the normal "Liked tracks" playlist → also downloaded
            page.locator(".mu-row").nth(1).locator("[data-act='track-menu']").click()
            page.wait_for_selector(".mu-sheet-item", timeout=8000)
            page.locator(".mu-sheet-item", has_text="Add to playlist").first.click()
            page.get_by_role("button", name="Liked tracks", exact=True).click()
            page.wait_for_timeout(300)
            check(
                "liking writes to the liked playlist",
                any(path == "/api/music/playlists/liked/tracks" for _method, path in calls),
                str(calls[-4:]),
            )
            page.click('[data-testid="music-nav-library"]')
            # Playlist cards carry `content-visibility: auto` (perf b8b1c75): a
            # freshly inserted card is not painted until the next frame, so its
            # innerText stays "" until then. Poll instead of reading once — the
            # string form of wait_for_function is blocked by the SPA CSP anyway.
            liked_playlist_seen = False
            for _ in range(40):
                if "Liked tracks" in page.inner_text("#mu-content"):
                    liked_playlist_seen = True
                    break
                page.wait_for_timeout(100)
            check("the library shows the liked playlist", liked_playlist_seen)
            page.click('[data-testid="music-nav-search"]')

            rows = []
            for _ in range(40):
                rows = page.evaluate("""() => new Promise((resolve, reject) => {
                    const req = indexedDB.open('ethos-music-db', 1);
                    req.onerror = () => reject(req.error);
                    req.onsuccess = () => {
                        const db = req.result;
                        const tx = db.transaction('rows', 'readonly');
                        const all = tx.objectStore('rows').getAll();
                        all.onsuccess = () => resolve(all.result.map((row) => ({
                            key: row.key, status: row.status, title: row.track && row.track.title,
                        })));
                        all.onerror = () => reject(all.error);
                    };
                })""")
                if any(row["status"] == "done" and row["title"] == "Testowy utwór" for row in rows):
                    break
                page.wait_for_timeout(250)
            check(
                "the playlist track and the liked track are downloaded",
                {"Testowy utwór", "Polubiony utwór"} <= {row["title"] for row in rows if row["status"] == "done"},
                str(rows),
            )

            # 4c. playlist cards + header report what is already on the device
            page.click('[data-testid="music-nav-library"]')
            page.wait_for_timeout(500)
            badges = page.locator(".mu-card-badge").all_inner_texts()
            check("playlist cards show a downloaded/total badge", any("/" in text for text in badges), str(badges))
            check("a fully downloaded playlist is marked as such", any("1/1" in text for text in badges), str(badges))
            page.click('[data-act="open-playlist"][data-id="pl1"]')
            page.wait_for_selector("[data-playlist-download]", timeout=8000)
            check(
                "the playlist header shows the offline count",
                "1 of 1" in page.inner_text("[data-playlist-download]"),
                page.inner_text("[data-playlist-download]"),
            )
            page.click('[data-act="back"]')
            page.wait_for_selector(".mu-h1", timeout=5000)
            check("back returns to the library", "Library" in page.inner_text("#mu-content"))

            # 4d. progress is inline on the phone — never the desktop task panel
            styled = page.evaluate("""async () => {
                const m = await import('/static/core/progress.js');
                const host = document.createElement('div');
                host.id = 'probe-task-host';
                document.body.appendChild(host);
                const task = m.startTask({ appId: 'music', title: 'probe', host });
                const inline = host.querySelector('.task-progress-item-inline');
                const panel = document.getElementById('taskProgressPanel');
                task.finish('done', { percent: 100 });
                m.clearFinishedTasks(null, { globalOnly: true });
                host.remove();
                const linked = [...document.styleSheets].some((sheet) => (sheet.href || '').includes('progress.css'));
                return { inline: !!inline, panel: !!panel, linked };
            }""")
            check(
                "the phone renders tasks inline and never mounts the desktop panel",
                styled["inline"] and not styled["panel"],
                str(styled),
            )

            # 4e. radio recents are rendered
            page.click('[data-testid="music-nav-radio"]')
            page.wait_for_selector("#mu-radio-recent .mu-row", timeout=8000)
            check("recently played stations are listed", "Recently played" in page.inner_text("#mu-radio-recent"))

            # 4f. a manual (non-playlist) download is pinned across a re-sync
            pinned = page.evaluate("""async () => {
                const offline = await import('/static/music/offline.js');
                const track = { id: 'vid00000000', title: 'Przypiety utwor', artist: 'Test', duration: 60, thumbnail: '' };
                offline.downloadTrack(track);
                for (let i = 0; i < 60; i++) {
                    await new Promise((resolve) => setTimeout(resolve, 100));
                    if (offline.hasLocal(track)) break;
                }
                const res = await fetch('/api/music/state', {
                    headers: { Authorization: 'Bearer ' + (localStorage.getItem('token') || '') },
                });
                const state = await res.json();
                offline.syncPlaylists(state.playlists);
                await new Promise((resolve) => setTimeout(resolve, 500));
                return {
                    has: offline.hasLocal(track),
                    rows: offline.downloadsSnapshot().map((row) => [row.track && row.track.title, row.status, !!row.pinned]),
                };
            }""")
            check(
                "a manual download outside a playlist survives a re-sync",
                pinned["has"] and any(row[0] == "Przypiety utwor" and row[2] for row in pinned["rows"]),
                str(pinned),
            )

            # 4g. resumable transfer: the first response is cut at 64 bytes, so
            # the client must keep them and ask for `Range: bytes=64-`.
            resume = page.evaluate("""async () => {
                const offline = await import('/static/music/offline.js');
                const track = { id: 'vid22222222', title: 'Wznawiany utwor', artist: 'Test', duration: 60, thumbnail: '' };
                offline.downloadTrack(track);
                for (let i = 0; i < 80; i++) {
                    await new Promise((resolve) => setTimeout(resolve, 100));
                    if (offline.hasLocal(track)) break;
                }
                const blobs = await new Promise((resolve, reject) => {
                    const req = indexedDB.open('ethos-music-db', 1);
                    req.onerror = () => reject(req.error);
                    req.onsuccess = () => {
                        const db = req.result;
                        const tx = db.transaction('blobs', 'readonly');
                        const all = tx.objectStore('blobs').getAll();
                        all.onsuccess = () => resolve(all.result.map((b) => [b.key, b.audio ? b.audio.size : 0]));
                        all.onerror = () => reject(all.error);
                    };
                });
                const audio = await import('/static/music/audio-store.js');
                const file = await audio.get('i:vid22222222');
                return { has: offline.hasLocal(track), row: offline.rowFor(track), blobs, fileSize: file ? file.size : 0, store: offline.audioMode() };
            }""")
            check("a cut audio transfer resumes with Range", cut["ranges"][:2] == ["", "bytes=64-"], str(cut["ranges"]))
            resume_key = resume["row"]["key"] if resume.get("row") else ""
            check(
                "the resumed track is stored whole, with no partial chunks",
                resume["has"]
                and resume["fileSize"] == len(BIG_WAV)
                and not any(key.startswith(resume_key + "#part:") for key, _size in resume["blobs"]),
                str(resume)[:300],
            )

            cancelled = page.evaluate("""async () => {
                const offline = await import('/static/music/offline.js');
                const track = { id: 'vid11111111', title: 'Anulowany utwor', artist: 'Test', duration: 60, thumbnail: '' };
                offline.downloadTrack(track);
                await offline.deleteDownload(track);
                await new Promise((resolve) => setTimeout(resolve, 900));
                return {
                    has: offline.hasLocal(track),
                    rows: offline.downloadsSnapshot().map((row) => row.track && row.track.title),
                };
            }""")
            check(
                "deleting a download removes it and it stays gone",
                not cancelled["has"] and "Anulowany utwor" not in cancelled["rows"],
                str(cancelled),
            )

            # 4d2. download progress engine: per-row percent/rate, in-place repaint,
            # sticky bar, byte-based task, pause/resume, cancel≠delete, mirroring.
            # `fetch` is patched inside the page so chunk timing is deterministic.
            page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
            page.wait_for_selector(".mu-dlbar", timeout=10000)
            engine = page.evaluate(r"""async () => {
                const offline = await import('/static/music/offline.js');
                const TOTAL = 1024 * 1024;
                const CHUNK = 16 * 1024;
                const original = window.fetch;
                const streams = [];
                const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                const until = async (fn, ms = 8000) => {
                    for (let i = 0; i < ms / 50; i += 1) {
                        const value = fn();
                        if (value) return value;
                        await sleep(50);
                    }
                    return null;
                };

                window.fetch = async (input, init = {}) => {
                    const url = typeof input === 'string' ? input : input.url;
                    if (!url.includes('/api/music/stream')) return original(input, init);
                    const headers = init.headers || {};
                    const range = headers.Range || headers.range || '';
                    const match = String(range).match(/bytes=(\d+)-/);
                    const start = match ? Number(match[1]) : 0;
                    const broken = url.includes('vidmissing');
                    streams.push({ start, broken });
                    if (broken) return new Response('nope', { status: 404 });
                    let sent = start;
                    const signal = init.signal;
                    const body = new ReadableStream({
                        async pull(controller) {
                            if (signal && signal.aborted) {
                                // a real fetch rejects the body when the signal aborts
                                controller.error(new DOMException('Aborted', 'AbortError'));
                                return;
                            }
                            const room = Math.min(CHUNK, TOTAL - sent);
                            if (room <= 0) { controller.close(); return; }
                            controller.enqueue(new Uint8Array(room));
                            sent += room;
                            await sleep(20);
                        },
                    });
                    return new Response(body, {
                        status: start ? 206 : 200,
                        headers: {
                            'content-type': 'audio/wav',
                            'content-range': `bytes ${start}-${TOTAL - 1}/${TOTAL}`,
                            'content-length': String(TOTAL - start),
                        },
                    });
                };

                const trackA = { id: 'vidslow001', title: 'Postep A', artist: 'Test', thumbnail: '' };
                const trackB = { id: 'vidslow002', title: 'Postep B', artist: 'Test', thumbnail: '' };
                const trackC = { id: 'vidslow003', title: 'Anulowany C', artist: 'Test', thumbnail: '' };
                const trackD = { id: 'vidslow004', title: 'Mirror D', artist: 'Test', thumbnail: '' };
                const keyOf = (track) => 'i:' + track.id;
                const out = {};

                offline.setDownloadParallelism(1);
                offline.downloadTrack(trackA);
                const node = await until(() => {
                    const el = document.querySelector('[data-dl-key="' + keyOf(trackA) + '"]');
                    return el && el.dataset.dlStatus === 'downloading' ? el : null;
                });
                if (node) node.dataset.probe = 'kept';
                const sample = await until(() => {
                    const row = offline.rowFor(trackA);
                    return row && row.bytes > 0 && row.bytes < row.bytes_total && row.rate > 0 ? row : null;
                });
                out.bytes = sample ? sample.bytes : 0;
                out.bytesTotal = sample ? sample.bytes_total : 0;
                out.rate = sample ? Math.round(sample.rate || 0) : 0;
                out.eta = sample ? Math.round(sample.eta || 0) : 0;
                out.status = sample ? sample.status : '';
                const pick = (selector) => document.querySelector('[data-dl-key="' + keyOf(trackA) + '"] ' + selector);
                const badge = pick('[data-dl-badge]');
                out.badge = badge ? badge.textContent.trim() : '';
                const fill = pick('[data-dl-fill]');
                out.fill = fill ? fill.style.width : '';
                await sleep(400);
                const again = document.querySelector('[data-dl-key="' + keyOf(trackA) + '"]');
                out.sameNode = !!again && again.dataset.probe === 'kept';
                const bar = document.querySelector('[data-dl-bar-text]');
                out.bar = bar ? bar.textContent : '';
                const step = document.querySelector('[data-testid="music-download-step"]');
                out.taskStep = step ? step.textContent : '';
                const sub = pick('[data-dl-sub]');
                out.rowBytes = sub ? sub.textContent.trim() : '';

                offline.downloadTrack(trackB);
                await sleep(120);
                await offline.pauseDownloads('manual');
                await sleep(250);
                out.pausedStatus = offline.rowFor(trackB) ? offline.rowFor(trackB).status : '';
                out.streamsWhilePaused = streams.length;
                out.pausedMeta = await new Promise((resolve) => {
                    const req = indexedDB.open('ethos-music-db', 1);
                    req.onerror = () => resolve(null);
                    req.onsuccess = () => {
                        const get = req.result.transaction('meta', 'readonly').objectStore('meta').get('paused');
                        get.onsuccess = () => resolve(get.result ? get.result.reason : null);
                        get.onerror = () => resolve(null);
                    };
                });
                await until(() => offline.hasLocal(trackA), 15000);
                out.heldWhilePaused = streams.length;
                await offline.resumeDownloads();
                out.resumed = !!await until(() => streams.length > out.heldWhilePaused);
                out.resumedStatus = !!await until(() => (offline.rowFor(trackB) || {}).status === 'done', 15000);

                offline.downloadTrack(trackC);
                const partial = await until(() => {
                    const row = offline.rowFor(trackC);
                    return row && row.bytes > 0 && row.status === 'downloading' ? row : null;
                });
                out.cancelBytesBefore = partial ? partial.bytes : 0;
                await offline.cancelDownload(keyOf(trackC));
                // the abort handler stores the bytes it already has, so a resume continues
                await until(() => ((offline.rowFor(trackC) || {}).parts || []).length > 0, 3000);
                await sleep(100);
                const cancelled = offline.rowFor(trackC);
                out.cancelledStatus = cancelled ? cancelled.status : 'gone';
                out.cancelledBytes = cancelled ? cancelled.bytes : 0;
                out.cancelledParts = cancelled ? (cancelled.parts || []).length : -1;
                streams.length = 0;
                offline.retryDownload(keyOf(trackC));
                await until(() => streams.length > 0);
                out.cancelResumeRange = streams.length ? streams[0].start : -1;
                await until(() => offline.hasLocal(trackC), 15000);

                offline.downloadPlaylist([trackD]);
                await until(() => offline.hasLocal(trackD), 15000);
                out.mirrorPinned = !!(offline.rowFor(trackD) || {}).pinned;
                // the real state keeps the fixture playlists' downloads; the stranger
                // track only exists so the mirror has a non-empty desired set.
                const stateRes = await original('/api/music/state', {
                    headers: { Authorization: 'Bearer ' + (localStorage.getItem('token') || '') },
                });
                const state = await stateRes.json();
                const stranger = { id: 'pl9', name: 'Inna', tracks: [{ id: 'vidother01', title: 'Inny', artist: 'x', thumbnail: '' }] };
                await offline.syncPlaylists([...(state.playlists || []), stranger]);
                await sleep(300);
                const afterMirror = offline.rowFor(trackD);
                out.mirrorRemoved = !afterMirror;
                out.mirrorOrphan = !!(afterMirror && afterMirror.orphan);
                await offline.syncPlaylists(state.playlists || []);
                const idle = (row) => !['queued', 'downloading', 'waiting', 'paused'].includes(row.status);
                await until(() => offline.downloadsSnapshot().every(idle), 20000);
                out.fixtureRestored = await until(() => offline.hasLocal('i:vid12345678'), 15000);

                offline.downloadTrack({ id: 'vidmissing', title: 'Brak zdroju', artist: 'Test', thumbnail: '' });
                await until(() => offline.downloadsSnapshot().every(idle), 20000);
                await until(() => (offline.rowFor('i:vidmissing') || {}).status === 'failed', 10000);
                out.failedStatus = (offline.rowFor('i:vidmissing') || {}).status;
                out.taskFailed = !!await until(() => document.querySelector('[data-testid="music-download-item"].is-failed'), 8000);
                const retry = document.querySelector('[data-testid="music-download-item"].is-failed [data-testid="music-download-retry"]');
                out.retryVisible = !!retry && getComputedStyle(retry).display !== 'none';

                window.fetch = original;
                offline.setDownloadParallelism(4);
                return out;
            }""")
            check(
                "a running download reports bytes, rate and ETA per row",
                engine["bytes"] > 0
                and engine["bytesTotal"] > engine["bytes"]
                and engine["rate"] > 0
                and engine["eta"] > 0,
                str(engine)[:300],
            )
            check(
                "the row badge shows a live percentage, not the word 'pobieranie'",
                engine["badge"].endswith("%") and engine["badge"] != "100%",
                str(engine["badge"]),
            )
            check(
                "the row draws a progress bar",
                engine["fill"].endswith("%") and engine["fill"] != "0%",
                str(engine["fill"]),
            )
            check("progress repaints do not rebuild the downloads list", engine["sameNode"], str(engine)[:200])
            check(
                "the sticky bar reports bytes and speed", "B" in engine["bar"] and "/s" in engine["bar"], engine["bar"]
            )
            check(
                "the phone shows download progress in its own row, not a task panel",
                "/" in (engine.get("rowBytes") or "") and "B" in (engine.get("rowBytes") or ""),
                str(engine.get("rowBytes"))[:120],
            )
            check(
                "pause holds the queue without losing the row",
                engine["pausedStatus"] == "paused" and engine["heldWhilePaused"] == 1,
                str(engine)[:300],
            )
            check(
                "the pause survives a reload (persisted in IndexedDB)",
                engine["pausedMeta"] == "manual",
                str(engine["pausedMeta"]),
            )
            check("resume continues the queue", engine["resumed"] and engine["resumedStatus"], str(engine)[:300])
            check(
                "cancel keeps the row and its bytes",
                engine["cancelledStatus"] == "cancelled"
                and engine["cancelledBytes"] > 0
                and engine["cancelledParts"] > 0,
                f"{engine['cancelledStatus']} bytes={engine['cancelledBytes']} parts={engine['cancelledParts']}",
            )
            check(
                "resuming a cancelled track continues with Range",
                engine["cancelResumeRange"] == engine["cancelBytesBefore"] > 0,
                f"{engine['cancelResumeRange']} vs {engine['cancelBytesBefore']}",
            )
            check(
                "a mirrored download that left the playlist stays as an orphan (never auto-deleted)",
                engine["mirrorPinned"] is False and engine["mirrorOrphan"] is True and engine["fixtureRestored"],
                f"pinned={engine['mirrorPinned']} orphan={engine['mirrorOrphan']} restored={engine['fixtureRestored']}",
            )
            check(
                "a permanent failure marks the downloaded row as failed",
                engine["failedStatus"] == "failed",
                f"{engine['failedStatus']}",
            )

            # 4d3. shell: tablet rail, touch targets, no horizontal scroll
            page.set_viewport_size({"width": 1024, "height": 768})
            page.wait_for_timeout(350)
            shell = page.evaluate(
                """() => {
                const nav = document.getElementById('mu-nav');
                const tablet = document.querySelector('.mu-navitem-tablet');
                const items = [...document.querySelectorAll('.mu-navitem')].filter((el) => el.offsetParent !== null);
                return {
                    navDir: getComputedStyle(nav).flexDirection,
                    railWidth: Math.round(nav.getBoundingClientRect().width),
                    tabletVisible: !!tablet && tablet.offsetParent !== null,
                    minItemHeight: Math.round(Math.min(...items.map((el) => el.getBoundingClientRect().height))),
                    overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
                };
            }"""
            )
            check(
                "tablet widths turn the bottom bar into a rail",
                shell["navDir"] == "column" and shell["railWidth"] < 140,
                str(shell),
            )
            check("the rail exposes Downloads as a seventh entry", shell["tabletVisible"], str(shell))
            check("nav targets are at least 44 px tall", shell["minItemHeight"] >= 44, str(shell["minItemHeight"]))
            check("the tablet layout does not scroll horizontally", not shell["overflow"], str(shell))
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(250)
            phone = page.evaluate(
                """() => {
                const tablet = document.querySelector('.mu-navitem-tablet');
                return {
                    hidden: !tablet || tablet.offsetParent === null,
                    overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
                };
            }"""
            )
            check("the phone keeps six tabs (Downloads hidden)", phone["hidden"], str(phone))
            check("the phone layout does not scroll horizontally", not phone["overflow"], str(phone))

            # 4d4. mini player transport + swipe gestures
            page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                engine.playQueue([
                    { id: 'vid22222222', title: 'Wznawiany utwor', artist: 'Test', thumbnail: '' },
                    { id: 'vid11111111', title: 'Anulowany utwor', artist: 'Test', thumbnail: '' },
                ], 0);
            }"""
            )
            page.wait_for_selector('[data-testid="music-mini"]', state="visible", timeout=5000)
            mini = page.evaluate(
                """() => ({
                prev: !!document.getElementById('mu-mini-prev'),
                next: !!document.getElementById('mu-mini-next'),
                seek: !!document.getElementById('mu-mini-seek'),
            })"""
            )
            check("the mini player has prev/next and a seek bar", all(mini.values()), str(mini))
            page.evaluate(
                """() => {
                window.__swipe = (id, fromY, toY) => {
                    const el = document.getElementById(id);
                    const fire = (type, y) => {
                        const touch = new Touch({ identifier: 1, target: el, clientX: 200, clientY: y });
                        el.dispatchEvent(new TouchEvent(type, {
                            bubbles: true, cancelable: true,
                            touches: type === 'touchend' ? [] : [touch], changedTouches: [touch],
                        }));
                    };
                    fire('touchstart', fromY);
                    fire('touchend', toY);
                };
            }"""
            )
            page.evaluate("() => window.__swipe('mu-mini', 320, 120)")
            page.wait_for_timeout(250)
            check("swiping up on the mini player opens the player", page.is_visible('[data-testid="music-player"]'))
            page.evaluate("() => window.__swipe('mu-player', 120, 320)")
            page.wait_for_timeout(250)
            check("swiping down closes the player", not page.is_visible('[data-testid="music-player"]'))

            # 4d5. playback rate, sleep "end of track", history throttle
            page.click("#mu-mini-title")
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=5000)
            page.click("#mu-rate")
            page.click("#mu-rate")
            page.wait_for_timeout(200)
            rate = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                return { rate: engine.audio.playbackRate, stored: JSON.parse(localStorage.getItem('ethos.music.rate') || '{}') };
            }"""
            )
            check("the rate chip cycles to 1,5×", abs(rate["rate"] - 1.5) < 0.001, str(rate))
            check(
                "the chosen rate is remembered per kind",
                abs(float(rate["stored"].get("track", 0)) - 1.5) < 0.001,
                str(rate),
            )
            sleep = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                const before = engine.index;
                engine.setSleepTimer('end-of-track');
                engine.audio.dispatchEvent(new Event('ended'));
                return { mode: engine.sleepMode, moved: engine.index !== before };
            }"""
            )
            check(
                "the sleep timer can stop at the end of the track",
                sleep["mode"] == "off" and not sleep["moved"],
                str(sleep),
            )
            history_before = history["count"]
            page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                const track = { id: 'vidhistory01', title: 'Historia utwor', artist: 'Test', thumbnail: '' };
                engine.playQueue([track], 0);
                await new Promise((resolve) => setTimeout(resolve, 400));
                engine.playQueue([track], 0);
                await new Promise((resolve) => setTimeout(resolve, 400));
            }"""
            )
            check(
                "a played track reaches the NAS history exactly once",
                history["count"] == history_before + 1,
                f"{history_before} -> {history['count']}",
            )
            check(
                "Home mirrors the played track locally",
                any((item or {}).get("title") == "Historia utwor" for item in history["tracks"]),
                str(history["tracks"])[:200],
            )
            page.click("#mu-player-close")

            # 4d6. NAS library tab: list + playback through library-file
            page.click('[data-testid="music-nav-library"]')
            page.wait_for_selector('[data-act="lib-tab"]', timeout=8000)
            page.click('[data-act="lib-tab"][data-tab="server"]')
            page.wait_for_selector("[data-server-list] .mu-row", timeout=8000)
            # Same content-visibility: auto caveat as the liked-playlist check:
            # rows exist in the DOM immediately but their innerText is "" until
            # Chromium paints them. Poll until the rows carry rendered text.
            server_rows = []
            for _ in range(40):
                server_rows = page.locator("[data-server-list] .mu-row").all_inner_texts()
                if any(text.strip() for text in server_rows):
                    break
                page.wait_for_timeout(100)
            check(
                "the NAS library tab lists the server files",
                any("Plik z NAS" in text for text in server_rows),
                str(server_rows)[:200],
            )
            page.locator("[data-server-list] .mu-row").first.click()
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=5000)
            page.wait_for_timeout(600)
            check(
                "a NAS library row plays through library-file",
                any(path == "/api/music/library-file" for _method, path in calls),
                str(calls[-6:]),
            )
            page.click("#mu-player-close")

            # 4d7. "Download to NAS": playlist ids + a finished task card
            page.click('[data-act="lib-tab"][data-tab="playlists"]')
            page.wait_for_selector('[data-act="open-playlist"][data-id="pl1"]', timeout=8000)
            page.click('[data-act="open-playlist"][data-id="pl1"]')
            page.wait_for_selector('[data-act="batch-to-nas"]', timeout=8000)
            page.click('[data-act="batch-to-nas"]')
            nas_task = page.wait_for_selector('[data-testid="music-nas-item"].is-done', state="attached", timeout=15000)
            check(
                "'Download to NAS' sends the playlist ids",
                bool(batch["requests"]) and bool(batch["requests"][-1].get("video_ids")),
                str(batch["requests"])[:200],
            )
            check("the NAS batch ends as a finished task", nas_task is not None)

            # 4d8. queue → playlist
            page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                engine.playQueue([
                    { id: 'kolejka1', title: 'Kolejka 1', artist: 'Test', thumbnail: '' },
                    { id: 'kolejka2', title: 'Kolejka 2', artist: 'Test', thumbnail: '' },
                ], 0);
            }"""
            )
            page.click("#mu-mini-title")
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=5000)
            page.click("#mu-queue-btn")
            page.click("#mu-queue-save")
            page.wait_for_selector(".mu-sheet-input", timeout=5000)
            page.fill(".mu-sheet-input", "Kolejka testowa")
            page.click(".mu-sheet .mu-btn.primary")
            page.wait_for_timeout(900)
            check(
                "saving the queue creates a playlist with its tracks",
                created["name"] == "Kolejka testowa" and len(created["tracks"]) == 2,
                str(created)[:200],
            )
            page.click("#mu-player-close")

            # 4d9. failed search → error card → retry
            fail["search"] = True
            page.click('[data-testid="music-nav-search"]')
            page.fill("#mu-search-input", "boom")
            page.press("#mu-search-input", "Enter")
            page.wait_for_selector(".mu-error", timeout=8000)
            check(
                "a failed search shows an error card with retry",
                page.locator('.mu-error [data-act="retry-view"]').count() == 1,
                page.inner_text(".mu-error"),
            )
            fail["search"] = False
            page.click('.mu-error [data-act="retry-view"]')
            page.wait_for_selector("#mu-results .mu-row-title", timeout=8000)
            check("retry re-runs the failed search", page.locator("#mu-results .mu-row-title").count() > 0)

            # 4d10. playlist reorder persists through PATCH /order
            playlist["tracks"].append(
                {
                    "id": "vid87654321",
                    "title": "Polubiony utwor",
                    "artist": "Test Artysta",
                    "duration": 200,
                    "thumbnail": "",
                }
            )
            order_before = [f"{track.get('id', '')}|{track.get('title', '')}" for track in playlist["tracks"]]
            page.click('[data-testid="music-nav-library"]')
            page.wait_for_selector('[data-act="refresh-library"]', timeout=8000)
            page.click('[data-act="refresh-library"]')
            page.wait_for_timeout(500)
            page.wait_for_selector('[data-act="open-playlist"][data-id="pl1"]', timeout=8000)
            page.click('[data-act="open-playlist"][data-id="pl1"]')
            page.wait_for_selector('.mu-row[data-ctx="playlist"]', timeout=8000)
            playlist_rows = page.locator('.mu-row[data-ctx="playlist"]')
            check("the playlist shows both tracks", playlist_rows.count() >= 2, str(playlist_rows.count()))
            playlist_rows.nth(1).locator('[data-act="track-menu"]').click()
            page.wait_for_selector(".mu-sheet-item", timeout=5000)
            page.locator(".mu-sheet-item", has_text="Move up").first.click()
            page.wait_for_timeout(600)
            check(
                "moving a track up sends the new order",
                reorder["keys"][:2] == [order_before[1], order_before[0]],
                f"{reorder['keys']} vs {order_before}",
            )
            titles_after = page.locator('.mu-row[data-ctx="playlist"] .mu-row-title').all_inner_texts()
            check(
                "the moved track is first after the repaint",
                bool(titles_after) and titles_after[0] == "Polubiony utwor",
                str(titles_after),
            )

            # 4d11. podcast auto-download per subscription
            state["podcasts"]["subscribed"] = [
                {
                    "id": "pod1",
                    "title": "Pod testowy",
                    "cover": "",
                    "rss_url": "https://feed.example.com/pod1.xml",
                }
            ]
            page.goto(f"{base}/music?view=podcasts", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.wait_for_selector('[data-act="open-podcast"][data-id="pod1"]', timeout=12000)
            page.click('[data-act="open-podcast"][data-id="pod1"]')
            page.wait_for_selector('[data-act="podcast-auto"]', timeout=10000)
            page.click('[data-act="podcast-auto"]')
            page.wait_for_timeout(1800)
            auto = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.kind === 'episode');
                return {
                    pref: JSON.parse(localStorage.getItem('ethos.music.podcastAuto') || '[]'),
                    rows: rows.map((row) => [row.track && row.track.title, row.status]),
                };
            }"""
            )
            check("the podcast auto-download preference is stored", "pod1" in auto["pref"], str(auto))
            check(
                "enabling it queues the newest episode",
                any(row[0] == "Odcinek pierwszy" for row in auto["rows"]),
                str(auto),
            )
            check("the episode lands on the device", any(row[1] == "done" for row in auto["rows"]), str(auto))

            # 4d12. durability: OPFS files, persist, orphans, verify/repair
            durable = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const audio = await import('/static/music/audio-store.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track);
                const key = rows.length ? rows[0].key : '';
                const file = key ? await audio.get(key) : null;
                const url = key ? await offline.localAudio(key) : null;
                return {
                    mode: offline.audioMode(),
                    fileSize: file ? file.size : 0,
                    blobUrl: typeof url === 'string' && url.startsWith('blob:'),
                    persisted: await offline.isPersisted(),
                    report: offline.stats(),
                };
            }"""
            )
            check(
                "audio files live in OPFS and play from there",
                durable["mode"] == "opfs" and durable["fileSize"] > 0 and durable["blobUrl"],
                str(durable)[:300],
            )
            check(
                "the offline store reports its durability state",
                isinstance(durable["persisted"], bool) and durable["report"]["store"] == "opfs",
                str(durable)[:300],
            )

            orphan = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track && !row.pinned);
                const row = rows[0];
                if (!row) return { skipped: true };
                await offline.syncPlaylists([{ id: 'plx', name: 'X', tracks: [{ id: 'vidsomeone', title: 'Ktos', artist: 'x' }] }]);
                const after = offline.rowFor(row.key);
                return {
                    skipped: false,
                    kept: !!after,
                    orphan: !!(after && after.orphan),
                    listed: offline.orphans().some((entry) => entry.key === row.key),
                };
            }"""
            )
            check(
                "a track that left every playlist is kept as an orphan",
                orphan.get("skipped") or (orphan["kept"] and orphan["orphan"] and orphan["listed"]),
                str(orphan),
            )

            page.goto(f"{base}/music?view=maintenance", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.wait_for_selector('[data-act="orphan-delete"]', timeout=10000)
            orphans_before = page.locator('[data-act="orphan-delete"]').count()
            check("maintenance lists the orphaned download", orphans_before > 0, str(orphans_before))
            orphans_state = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const before = offline.orphans().map((row) => row.key);
                const first = document.querySelector('[data-act="orphan-delete"]');
                if (!first) return { before, clicked: false, after: before };
                first.click();
                await new Promise((resolve) => setTimeout(resolve, 800));
                return { before, clicked: true, after: offline.orphans().map((row) => row.key) };
            }"""
            )
            check(
                "maintenance frees space only when asked",
                orphans_state["clicked"] and len(orphans_state["after"]) < len(orphans_state["before"]),
                str(orphans_state)[:300],
            )

            repair = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const audio = await import('/static/music/audio-store.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track);
                const row = rows[rows.length - 1];
                if (!row) return { skipped: true };
                await audio.del(row.key);
                const result = await offline.verifyAll();
                const after = offline.rowFor(row.key);
                return { skipped: false, result, status: after ? after.status : 'gone' };
            }"""
            )
            check(
                "'Check downloads' detects a missing file and re-queues it",
                repair.get("skipped")
                or (
                    repair["result"]["missing"] >= 1
                    and repair["status"] in ("queued", "downloading", "waiting", "done")
                ),
                str(repair)[:300],
            )

            page.goto(f"{base}/music?view=settings", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.wait_for_selector("[data-durability]", timeout=10000)
            durability_text = page.inner_text("[data-durability]")
            check(
                "Settings shows the durability state",
                "Persistent on device" in durability_text
                and ("OPFS" in durability_text or "IndexedDB" in durability_text),
                durability_text[:200],
            )
            check(
                "Settings offers 'Check downloads'",
                page.locator('[data-act="verify-downloads"]').count() >= 1,
            )

            # 4d12b. #265 — touch targets: Settings controls, chips and tabs must
            # expose a ≥44 px hit area (transparent ::after / label strips) while
            # the visible box stays unchanged. Two-layer measurement:
            #   1. geometry — the computed pseudo-element really declares the
            #      extension (inset/size), so control + overlay ≥ 44 px;
            #   2. real hit test — elementFromPoint inside the control's own
            #      upward extension resolves to the control itself. Only the
            #      upward direction is probed: where rows are tighter than 44 px
            #      (settings rows, wrapped button rows) the downward extensions
            #      of neighbours overlap and paint order hands the boundary to
            #      the later control — an accepted WCAG 2.5.5 trade-off, not a
            #      dead zone (the tap still lands on an interactive target).
            hit_area = page.evaluate(
                """() => {
                const name = (e) => (e == null ? 'null' : e.tagName + '.' + String(e.className).slice(0, 22));
                const topAt = (x, y) => {
                    if (y < 0 || y > window.innerHeight || x < 0 || x > window.innerWidth) return 'offscreen';
                    const els = document.elementsFromPoint(x, y);
                    return els.length ? els[0] : null;
                };
                const selfHit = (el, res) => res !== 'offscreen' && res != null && (res === el || el.contains(res));
                // Settings: <label class="mu-hit"> strips (8 px) or 44×44 overlay.
                const settings = [...document.querySelectorAll('.mu-hit')].map((hit) => {
                    const ctl = hit.querySelector('select, input');
                    if (!ctl) return { label: '?', ok: false };
                    hit.scrollIntoView({ block: 'center', behavior: 'instant' });
                    const cr = ctl.getBoundingClientRect();
                    const x = cr.left + cr.width / 2;
                    const up = topAt(x, cr.top - 4);          // mid-strip probe
                    const isCheck = hit.classList.contains('mu-hit-check');
                    const cs = getComputedStyle(hit, isCheck ? '::after' : '::before');
                    const geom = isCheck
                        ? cs.width === '44px' && cs.height === '44px'
                        : cs.content !== 'none' && cs.position === 'absolute' && cs.height === '8px';
                    return { label: ctl.id || '?', ok: selfHit(hit, up) && geom, h: Math.round(cr.height),
                        up: up === 'offscreen' ? up : name(up), geom };
                });
                const smallBtns = [...document.querySelectorAll('.mu-btn.small')]
                    .filter((b) => b.getBoundingClientRect().width > 0)
                    .map((b) => {
                        b.scrollIntoView({ block: 'center', behavior: 'instant' });
                        const r = b.getBoundingClientRect();
                        const up = topAt(r.left + r.width / 2, r.top - 3);   // mid-extension probe
                        const cs = getComputedStyle(b, '::after');
                        const geom = cs.content !== 'none' && cs.position === 'absolute' && cs.top === '-7px';
                        return { label: b.dataset.act || '?', ok: selfHit(b, up) && geom, h: Math.round(r.height),
                            up: up === 'offscreen' ? up : name(up), geom };
                    });
                return { settings, smallBtns };
            }"""
            )
            bad_settings = [h for h in hit_area["settings"] if not h["ok"]]
            check(
                "Settings selects/checkboxes expose a ≥44 px hit area",
                hit_area["settings"] and not bad_settings,
                str(bad_settings or hit_area["settings"])[:1200],
            )
            bad_btns = [b for b in hit_area["smallBtns"] if not b["ok"]]
            check(
                "Settings small buttons expose a ≥44 px hit area",
                hit_area["smallBtns"] and not bad_btns,
                str(bad_btns or hit_area["smallBtns"])[:1200],
            )

            page.goto(f"{base}/music?view=search", wait_until="domcontentloaded")
            page.wait_for_selector(".mu-chip", state="visible", timeout=10000)
            chip_area = page.evaluate(
                """() => [...document.querySelectorAll('.mu-chip')]
                .filter((c) => c.getBoundingClientRect().width > 0)
                .map((c) => {
                c.scrollIntoView({ block: 'center', behavior: 'instant' });
                const r = c.getBoundingClientRect();
                const x = r.left + r.width / 2;
                const at = (y) => {
                    if (y < 0 || y > window.innerHeight) return 'offscreen';
                    const els = document.elementsFromPoint(x, y);
                    return els.length ? els[0] : null;
                };
                // ±2 px: inside the chip's own 4 px extension, clear of the
                // sub-pixel seam at the very edge and of the next row (chip row
                // pitch is exactly 44 px, so neighbours tile without overlap).
                const up = at(r.top - 2);
                const down = at(r.bottom + 2);
                const self = (res) => res !== 'offscreen' && res != null && (res === c || c.contains(res));
                const cs = getComputedStyle(c, '::after');
                const geom = cs.content !== 'none' && cs.position === 'absolute' && cs.top === '-4px';
                return { text: (c.textContent || '').trim().slice(0, 20), ok: self(up) && self(down) && geom,
                    h: Math.round(r.height), geom,
                    up: up === 'offscreen' ? up : (up ? up.tagName + '.' + String(up.className).slice(0, 22) : 'null'),
                    down: down === 'offscreen' ? down : (down ? down.tagName + '.' + String(down.className).slice(0, 22) : 'null') };
            })"""
            )
            bad_chips = [c for c in chip_area if not c["ok"]]
            check(
                "search chips expose a ≥44 px hit area",
                chip_area and not bad_chips,
                str(bad_chips or chip_area)[:1200],
            )

            page.goto(f"{base}/music?view=library", wait_until="domcontentloaded")
            page.wait_for_timeout(600)
            tab_area = page.evaluate(
                """() => [...document.querySelectorAll('.mu-tab')]
                .filter((t) => t.getBoundingClientRect().width > 0)
                .map((t) => {
                t.scrollIntoView({ block: 'center', behavior: 'instant' });
                const r = t.getBoundingClientRect();
                const x = r.left + r.width / 2;
                const at = (y) => {
                    if (y < 0 || y > window.innerHeight) return 'offscreen';
                    const els = document.elementsFromPoint(x, y);
                    return els.length ? els[0] : null;
                };
                const up = at(r.top - 1);   // mid-extension probe (2 px extension)
                const down = at(r.bottom + 1);
                const self = (res) => res !== 'offscreen' && res != null && (res === t || t.contains(res));
                const cs = getComputedStyle(t, '::after');
                const geom = cs.content !== 'none' && cs.position === 'absolute' && cs.top === '-2px';
                return { text: (t.textContent || '').trim().slice(0, 20), ok: self(up) && self(down) && geom,
                    h: Math.round(r.height), geom,
                    up: up === 'offscreen' ? up : (up ? up.tagName + '.' + String(up.className).slice(0, 22) : 'null'),
                    down: down === 'offscreen' ? down : (down ? down.tagName + '.' + String(down.className).slice(0, 22) : 'null') };
            })"""
            )
            bad_tabs = [t for t in tab_area if not t["ok"]]
            check(
                "library tabs expose a ≥44 px hit area",
                tab_area and not bad_tabs,
                str(bad_tabs or tab_area)[:1200],
            )

            # 4d13. a cleared download is restored from the NAS, not from YouTube
            stream_before = sum(1 for _m, path in calls if path == "/api/music/stream")
            library_before = sum(1 for _m, path in calls if path == "/api/music/library-file")
            restore = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const audio = await import('/static/music/audio-store.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track);
                if (!rows.length) return { skipped: true };
                const row = rows[0];
                await audio.del(row.key);                  // czyszczenie danych: plik znika
                offline.setNasLibrary([{
                    name: 'aaa.m4a', video_id: row.track.id,
                    url: '/api/music/library-file?name=aaa.m4a',
                }]);
                const verify = await offline.verifyAll();
                return { skipped: false, key: row.key, requeued: verify.requeued };
            }"""
            )
            if restore.get("skipped"):
                check("a missing download is restored from the NAS", False, "no downloaded row to test")
            else:
                page.wait_for_timeout(3000)
                restored = page.evaluate(
                    """async (key) => {
                    const offline = await import('/static/music/offline.js');
                    const row = offline.rowFor(key);
                    return { status: row?.status || '', source: row?.source || '' };
                }""",
                    restore["key"],
                )
                stream_after = sum(1 for _m, path in calls if path == "/api/music/stream")
                library_after = sum(1 for _m, path in calls if path == "/api/music/library-file")
                check(
                    "a missing download is restored from the NAS",
                    restored["status"] == "done" and restored["source"] == "nas" and library_after > library_before,
                    f"{restored} · stream {stream_before}->{stream_after} · library {library_before}->{library_after}",
                )

            # 4d14. no NAS copy → the stream is used (fallback unchanged)
            stream_before = sum(1 for _m, path in calls if path == "/api/music/stream")
            fallback = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                await offline.syncPlaylists([{ id: 'plz', name: 'Z', tracks: [
                    { id: 'vidnotonnas', title: 'Nie ma na NAS', artist: 'Test' },
                ] }]);
                return offline.downloadsSnapshot().some((row) => row.track?.id === 'vidnotonnas');
            }"""
            )
            page.wait_for_timeout(2500)
            stream_after = sum(1 for _m, path in calls if path == "/api/music/stream")
            check(
                "a track the NAS does not have still downloads from the stream",
                bool(fallback) and stream_after > stream_before,
                f"enqueued={fallback} stream {stream_before}->{stream_after}",
            )

            # 4d15. a hand-cancelled download is not resurrected by verify
            tomb = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const rows = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track);
                if (!rows.length) return { skipped: true };
                const track = rows[0].track;
                await offline.cancelDownload(track);
                const before = offline.rowFor(track)?.status || '';
                const verify = await offline.verifyAll();
                return {
                    skipped: false, before,
                    after: offline.rowFor(track)?.status || '',
                    removed: offline.wasRemoved(track),
                    requeued: verify.requeued,
                };
            }"""
            )
            check(
                "a hand-cancelled download is not re-queued",
                tomb.get("skipped") or (tomb["after"] == "cancelled" and tomb["removed"]),
                str(tomb),
            )

            # 4d16. wiped device: nothing downloads until the user decides
            wiped = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                const keys = offline.downloadsSnapshot().map((row) => row.key);
                await offline.deleteRows(keys);
                localStorage.removeItem('ethos.music.removed');   // pełne czyszczenie danych
                localStorage.setItem('ethos.music.offline.count', '5');
                return { lost: offline.downloadsLost(), rows: offline.downloadsSnapshot().length };
            }"""
            )
            check(
                "an emptied device is recognised as “downloads lost”",
                wiped["lost"] and wiped["rows"] == 0,
                str(wiped),
            )
            page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            try:
                page.wait_for_selector('[data-testid="dl-lost"]', timeout=8000)
                lost_card = page.locator('[data-testid="dl-lost"]').count()
            except Exception:  # noqa: BLE001 — the card is what we are testing
                lost_card = 0
            stream_before = sum(1 for _m, path in calls if path == "/api/music/stream")
            page.wait_for_timeout(1500)
            stream_after = sum(1 for _m, path in calls if path == "/api/music/stream")
            check(
                "the downloads view asks before re-downloading anything",
                lost_card == 1 and stream_after == stream_before,
                f"card={lost_card} stream {stream_before}->{stream_after}",
            )
            if lost_card:
                page.locator('[data-act="nas-restore"]').first.click()
                page.wait_for_timeout(2500)
                restored_rows = page.evaluate(
                    """async () => {
                    const offline = await import('/static/music/offline.js');
                    return offline.downloadsSnapshot().filter((row) => row.status === 'done').length;
                }"""
                )
                library_after = sum(1 for _m, path in calls if path == "/api/music/library-file")
                check(
                    "“Play from NAS” rebuilds the device from the server copies",
                    restored_rows >= 1 and library_after > library_before,
                    f"rows={restored_rows} library={library_after}",
                )
            else:
                check("“Play from NAS” rebuilds the device from the server copies", False, "no card")

            # 4d17. history + site data cleared: ask once, never re-download silently
            # A dedicated context without the mirror acknowledgement — exactly what a
            # phone looks like after "clear history + site data".
            wiped_ctx = browser.new_context(viewport={"width": 390, "height": 844})
            wiped = wiped_ctx.new_page()
            wiped.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            wiped.route("**/api/music/**", handler)
            stream_before = sum(1 for _m, path in calls if path == "/api/music/stream")
            wiped.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
            wiped.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            try:
                wiped.wait_for_selector('[data-testid="dl-lost"]', timeout=8000)
                decision = wiped.locator('[data-testid="dl-lost"]').count()
            except Exception:  # noqa: BLE001 — the card is what we are testing
                decision = 0
            wiped.wait_for_timeout(1500)
            stream_after = sum(1 for _m, path in calls if path == "/api/music/stream")
            check(
                "a wiped phone asks before downloading anything again",
                decision == 1 and stream_after == stream_before,
                f"card={decision} stream {stream_before}->{stream_after}",
            )
            if decision:
                library_before = sum(1 for _m, path in calls if path == "/api/music/library-file")
                wiped.locator('[data-act="nas-restore"]').first.click()
                wiped.wait_for_timeout(3000)
                rows_after = wiped.evaluate(
                    """async () => {
                    const offline = await import('/static/music/offline.js');
                    return offline.downloadsSnapshot().filter((row) => row.status === 'done').length;
                }"""
                )
                library_after = sum(1 for _m, path in calls if path == "/api/music/library-file")
                check(
                    "the wiped phone restores from the NAS copies",
                    rows_after >= 1 and library_after > library_before,
                    f"rows={rows_after} library {library_before}->{library_after}",
                )
            else:
                check("the wiped phone restores from the NAS copies", False, "no decision card")
            wiped_ctx.close()

            # 4d18. the account remembers how many files a device had
            status, cfg = api("GET", "/api/music/config")
            check(
                "the NAS reports the last device download count",
                status == 200 and "device_count" in cfg,
                f"{status} {str(cfg)[:120]}",
            )
            status, stored = api("POST", "/api/music/device-state", {"count": 7})
            status2, cfg2 = api("GET", "/api/music/config")
            check(
                "a client can report its download count",
                status == 200 and status2 == 200 and int(cfg2.get("device_count") or 0) == 7,
                f"{status} {stored} -> {cfg2.get('device_count')}",
            )

            # 4d19. swipe gestures on list rows (phone)
            swipe_page = context.new_page()
            swipe_page.add_init_script(
                f"localStorage.setItem('token', {json.dumps(token)});"
                "localStorage.setItem('ethos.music.offline.mirrorAck', '1');"
            )
            swipe_page.route("**/api/music/**", handler)
            swipe_page.goto(f"{base}/music", wait_until="domcontentloaded")
            swipe_page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            # Rows come from a search — the start page only has cards and tiles.
            swipe_page.click('[data-testid="music-nav-search"]')
            swipe_page.fill("#mu-search-input", "test")
            swipe_page.press("#mu-search-input", "Enter")
            swipe_page.wait_for_selector(".mu-swipe .mu-row", timeout=10000)
            swipe_page.wait_for_timeout(300)

            swipe_js = """(dx, dy = 0) => {
                const wrap = document.querySelector('.mu-swipe');
                const row = wrap && wrap.querySelector('.mu-row');
                if (!wrap || !row) return { error: 'no row' };
                const box = row.getBoundingClientRect();
                const x = box.left + box.width / 2;
                const y = box.top + box.height / 2;
                // The page listens to Pointer Events; synthetic Touch events would not
                // reach it, and Chrome turns a real finger into exactly these.
                const fire = (type, cx, cy) => row.dispatchEvent(new PointerEvent(type, {
                    bubbles: true, cancelable: true, composed: true,
                    pointerId: 1, pointerType: 'touch', isPrimary: true,
                    button: 0, buttons: type === 'pointerup' ? 0 : 1,
                    clientX: cx, clientY: cy,
                }));
                fire('pointerdown', x, y);
                for (let step = 1; step <= 6; step += 1) {
                    fire('pointermove', x + (dx * step) / 6, y + (dy * step) / 6);
                }
                fire('pointerup', x + dx, y + dy);
                return {
                    transform: row.style.transform || '',
                    strip: wrap.querySelectorAll('.mu-swipe-act').length,
                    key: wrap.dataset.swipeKey || '',
                };
            }"""
            swipe_page.evaluate(f"window.__swipe = {swipe_js}")

            calls.clear()
            right = swipe_page.evaluate("window.__swipe(90, 0)")
            swipe_page.wait_for_timeout(600)
            likes = [c for c in calls if c == "/api/music/liked"]
            player_open = swipe_page.evaluate("!document.getElementById('mu-player')?.hidden")
            heart = swipe_page.evaluate(
                "document.querySelector('.mu-swipe-act[data-act=\"swipe-like\"]')?.getAttribute('aria-pressed')"
            )
            check(
                "swiping a row right likes the track",
                isinstance(right, dict) and bool(right.get("strip")) and heart == "true",
                f"{right} · heart={heart} · {len(likes)} /liked",
            )
            check("a swipe never starts playback", not player_open, f"player open={player_open}")

            left = swipe_page.evaluate("window.__swipe(-90, 0)")
            swipe_page.wait_for_timeout(200)
            opened = swipe_page.evaluate(
                "(() => { const r = document.querySelector('.mu-swipe .mu-row'); return r ? r.style.transform : ''; })()"
            )
            check(
                "swiping left reveals the action strip",
                isinstance(left, dict) and "translateX(-" in (opened or ""),
                f"{left} transform={opened!r}",
            )

            calls.clear()
            swipe_page.evaluate("document.querySelector('.mu-swipe-act[data-act=\"swipe-queue\"]').click()")
            swipe_page.wait_for_timeout(500)
            queued = swipe_page.evaluate("document.getElementById('mu-queue-count')?.textContent || ''")
            check(
                "a strip action queues the track",
                str(queued).strip() not in ("", "0"),
                f"queue count={queued!r}",
            )

            swipe_page.evaluate("document.querySelector('[data-testid=\"music-nav-home\"]')?.click()")
            swipe_page.click('[data-testid="music-nav-search"]')
            swipe_page.press("#mu-search-input", "Enter")
            swipe_page.wait_for_selector(".mu-swipe .mu-row", timeout=8000)
            swipe_page.wait_for_timeout(200)
            vertical = swipe_page.evaluate("window.__swipe(0, 120)")
            swipe_page.wait_for_timeout(200)
            vertical_transform = swipe_page.evaluate(
                "document.querySelector('.mu-swipe .mu-row')?.style.transform || ''"
            )
            check(
                "a vertical drag scrolls instead of opening the strip",
                isinstance(vertical, dict) and vertical_transform == "",
                f"transform={vertical_transform!r}",
            )
            swipe_page.close()

            # 4d13. export: single track download + playlist ZIP + transfer settings
            page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.wait_for_selector(".mu-dl-list .mu-row", timeout=10000)
            page.locator('.mu-dl-list .mu-row [data-act="download-menu"]').first.click()
            page.wait_for_selector(".mu-sheet-item", timeout=5000)
            with page.expect_download(timeout=25000) as single:
                page.locator(".mu-sheet-item", has_text="Export to phone").first.click()
            check(
                "a track exports as a real file download",
                single.value.suggested_filename.endswith((".m4a", ".mp3", ".wav", ".webm", ".ogg")),
                single.value.suggested_filename,
            )

            page.goto(f"{base}/music?view=library", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.click('[data-act="open-playlist"][data-id="pl1"]')
            page.wait_for_selector('[data-act="export-playlist"]', timeout=8000)
            exported = page.evaluate(
                """() => {
                const clicks = [];
                const original = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function () {
                    clicks.push({ href: this.href, download: this.download });
                };
                try {
                    document.querySelector('[data-act="export-playlist"]').click();
                } finally {
                    HTMLAnchorElement.prototype.click = original;
                }
                return clicks;
            }"""
            )
            check(
                "the playlist exports through the token URL",
                bool(exported)
                and "playlist_id=pl1" in exported[0]["href"]
                and "token=" in exported[0]["href"]
                and exported[0]["href"].endswith(
                    "/api/music/export/zip?playlist_id=pl1&token=" + exported[0]["href"].split("token=")[-1]
                ),
                str(exported)[:300],
            )

            wifi = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                Object.defineProperty(navigator, 'connection', { configurable: true, value: { type: 'cellular' } });
                offline.setWifiOnly(true);
                offline.downloadTrack({ id: 'vidwifi001', title: 'Wifi test', artist: 'Test', thumbnail: '' });
                await new Promise((resolve) => setTimeout(resolve, 600));
                const row = offline.rowFor('i:vidwifi001');
                const result = { status: row ? row.status : 'gone', paused: offline.isPaused(), reason: offline.pauseReason() };
                offline.setWifiOnly(false);
                await offline.deleteRows(['i:vidwifi001']);
                return result;
            }"""
            )
            check(
                "'Wi-Fi only' pauses the queue on cellular",
                wifi["status"] == "paused" and wifi["paused"] and wifi["reason"] == "wifi",
                str(wifi),
            )

            prefetch = page.evaluate(
                """async () => {
                const offline = await import('/static/music/offline.js');
                offline.setPrefetchPerPlaylist(1);
                await offline.syncPlaylists([{ id: 'pf1', name: 'PF', tracks: [
                    { id: 'vidpf001', title: 'PF A', artist: 'x', thumbnail: '' },
                    { id: 'vidpf002', title: 'PF B', artist: 'x', thumbnail: '' },
                ] }]);
                const queued = ['i:vidpf001', 'i:vidpf002'].map((key) => !!offline.rowFor(key));
                offline.setPrefetchPerPlaylist(0);
                await offline.deleteRows(['i:vidpf001', 'i:vidpf002']);
                return { queued };
            }"""
            )
            check(
                "the playlist prefetch budget mirrors only the first N",
                prefetch["queued"] == [True, False],
                str(prefetch),
            )

            # 4d14. playback: EQ, per-podcast rate, sleep after N, A–B contract
            tuned = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                const saved = engine.setEq({ on: true, normalize: true, bands: [6, 4, 0, -1, -2] });
                const stored = JSON.parse(localStorage.getItem('ethos.music.eq') || 'null');
                engine.setEq({ on: false, normalize: false, bands: [0, 0, 0, 0, 0] });
                engine.setLoop(10, 20);
                const loop = engine.abLoop ? { ...engine.abLoop } : null;
                engine.clearLoop();
                return { saved, stored, loop, cleared: engine.abLoop };
            }"""
            )
            check(
                "the EQ applies five bands + normalisation and persists",
                tuned["saved"]["on"]
                and tuned["saved"]["bands"] == [6, 4, 0, -1, -2]
                and tuned["stored"]
                and tuned["stored"]["normalize"] is True,
                str(tuned)[:300],
            )
            check(
                "the A–B loop sets and clears",
                tuned["loop"] == {"a": 10, "b": 20} and tuned["cleared"] is None,
                str(tuned)[:300],
            )

            podcast_rate = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                localStorage.setItem('ethos.music.rateByPodcast', JSON.stringify({ pod1: 2 }));
                engine.playQueue([{ id: 'videp001', title: 'Odcinek', artist: 'Pod', is_episode: true, podcast_id: 'pod1', file_url: 'https://cdn.example.com/a.mp3' }], 0);
                await new Promise((resolve) => setTimeout(resolve, 400));
                const rate = engine.rate;
                localStorage.removeItem('ethos.music.rateByPodcast');
                engine.setRate(1, { silent: true });
                return { rate };
            }"""
            )
            check("a podcast rate overrides the global speed", podcast_rate["rate"] == 2, str(podcast_rate))

            sleep_tracks = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                engine.playQueue([
                    { id: 'vidsleep001', title: 'Sen 1', artist: 'x', thumbnail: '' },
                    { id: 'vidsleep002', title: 'Sen 2', artist: 'x', thumbnail: '' },
                ], 0);
                await new Promise((resolve) => setTimeout(resolve, 300));
                const before = engine.index;
                engine.setSleepTracks(1);
                engine.audio.dispatchEvent(new Event('ended'));
                return { mode: engine.sleepMode, tracks: engine.sleepTracks, paused: engine.audio.paused, moved: engine.index !== before };
            }"""
            )
            check(
                "sleep after N tracks stops without advancing",
                sleep_tracks["mode"] == "off"
                and sleep_tracks["tracks"] == 0
                and sleep_tracks["paused"]
                and not sleep_tracks["moved"],
                str(sleep_tracks),
            )

            # 4d. downloads are parallel by default and the setting sticks
            page.click('[data-testid="music-nav-settings"]')
            page.wait_for_selector("#mu-parallel", timeout=8000)
            check("download parallelism defaults to 4", page.input_value("#mu-parallel") == "4")
            page.select_option("#mu-parallel", "2")
            page.wait_for_timeout(150)
            check(
                "the parallelism choice is kept on the device",
                page.evaluate("localStorage.getItem('ethos.music.parallel')") == "2",
            )

            # 5. offline reload: shell from the SW, library from the IDB snapshot
            mode["offline"] = True
            context.set_offline(True)
            page.goto(f"{base}/music?view=downloads", wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="music-app"]', state="visible", timeout=15000)
            page.wait_for_selector(".mu-row-title", timeout=8000)
            check("the downloaded track is listed offline", "Testowy utwór" in page.inner_text("#mu-content"))
            check("the offline pill is shown", page.evaluate("!document.getElementById('mu-net').hidden"))

            # 6. playback prefers the stored copy (blob, no network)
            stream_before = sum(1 for _m, path in calls if path == "/api/music/stream")
            offline_rows = page.evaluate("""async () => {
                const offline = await import('/static/music/offline.js');
                return offline.downloadsSnapshot().map((row) => [row.track && row.track.title, row.status, row.bytes, !!row.verified]);
            }""")
            check(
                "the downloaded track is still done after the reload",
                any(row[0] == "Testowy utwór" and row[1] == "done" for row in offline_rows),
                str(offline_rows)[:300],
            )
            page.locator(".mu-dl-list .mu-row", has_text="Testowy utwór").first.click()
            page.wait_for_selector('[data-testid="music-player"]', state="visible", timeout=8000)
            page.wait_for_timeout(1200)
            check("tapping a download opens the player", page.is_visible('[data-testid="music-player"]'))
            check(
                "the player shows the downloaded track",
                any(
                    title in page.inner_text('[data-testid="music-player"]')
                    for title in ("Testowy utwór", "Polubiony utwór")
                ),
                page.inner_text('[data-testid="music-player"]')[:120],
            )
            stream_after = sum(1 for _m, path in calls if path == "/api/music/stream")
            check(
                "offline playback does not hit the stream proxy",
                stream_after == stream_before,
                f"{stream_before} -> {stream_after}",
            )

            stored = page.evaluate(
                """async () => {
                const audio = await import('/static/music/audio-store.js');
                const offline = await import('/static/music/offline.js');
                const keys = await audio.list();
                let bytes = 0;
                for (const key of keys) {
                    const file = await audio.get(key);
                    if (file) bytes += file.size;
                }
                return { keys, bytes, mode: offline.audioMode(), stats: offline.stats() };
            }"""
            )
            check(
                "the audio file is stored on the device (OPFS)",
                stored["mode"] == "opfs" and stored["bytes"] >= len(WAV) and bool(stored["keys"]),
                str(stored)[:300],
            )

            # 7. offline-first: search + "play from the device only" without the NAS
            page.click("#mu-player-close")
            page.click('[data-testid="music-nav-search"]')
            page.fill("#mu-search-input", "testowy")
            page.press("#mu-search-input", "Enter")
            page.wait_for_timeout(800)
            offline_results = page.inner_text("#mu-results")
            check(
                "offline search finds downloaded tracks",
                "On this device" in offline_results,
                offline_results[:220],
            )
            check(
                "offline search lists the local row",
                page.locator("#mu-results .mu-row-title").count() > 0,
                str(page.locator("#mu-results .mu-row-title").count()),
            )
            skipped = page.evaluate(
                """async () => {
                const { engine } = await import('/static/music/player.js');
                engine.setOfflineOnly(true);
                engine.playQueue([
                    { id: 'vid12345678', title: 'Testowy utwor', artist: 'Test', thumbnail: '' },
                    { id: 'vidnothere', title: 'Nie ma go', artist: 'Test', thumbnail: '' },
                ], 1);
                await new Promise((resolve) => setTimeout(resolve, 400));
                return { index: engine.index, offlineOnly: engine.offlineOnly, title: (engine.current || {}).title };
            }"""
            )
            page.wait_for_timeout(300)
            check(
                "'play from the device only' skips a missing track",
                skipped["index"] == 0 and skipped["title"] == "Testowy utwor",
                str(skipped),
            )
            check(
                "the skipped tracks are reported once",
                "Skipped" in page.inner_text("#toastContainer"),
                page.inner_text("#toastContainer")[:200],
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
