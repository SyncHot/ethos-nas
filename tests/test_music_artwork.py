#!/usr/bin/env python3
"""Music artwork proxy rewrites (#109).

Discovery covers (podcast/radio/library/feed) arrive as remote CDN URLs, which
the strict CSP (``img-src 'self' data: blob:``, backend/main.py) blocks in
every ``<img>``. Every image URL that leaves the music API must therefore be
rewritten to the same-origin relay ``/api/music/thumb`` — idempotently, so the
rewrite can be applied at every layer without double-prefixing.

Runs entirely in-process (no server, no network): DNS and the upstream opener
are faked, following tests/test_music_episode_proxy.py.

    .venv/bin/python tests/test_music_artwork.py
"""

import asyncio
import os
import sys
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Importing the routers registers JSON stores — keep them out of backend/data/.
os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-music-artwork-"))

from backend.routers import music as M  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class FakeUpstream:
    """Minimal stand-in for the opener response /thumb consumes."""

    def __init__(self, ctype: str, body: bytes = PNG):
        self.headers = {"Content-Type": ctype}
        self.status = 200
        self._body = body
        self.closed = False

    def read(self, size=-1):
        out, self._body = self._body[:size], self._body[size:]
        return out

    def close(self):
        self.closed = True


def test_proxy_artwork_unit() -> None:
    print("\n[_proxy_artwork]")
    p = M._proxy_artwork
    url = "https://d3t3ozftmdmh3i.cloudfront.net/producer/1832040/cover.jpg"
    check("rewrites a remote https URL", p(url) == M.ARTWORK_PROXY_PREFIX + urllib.parse.quote(url, safe=""), p(url))
    check("idempotent on its own output", p(p(url)) == p(url))
    check("passes a local path through", p("/static/icons/music-512.png") == "/static/icons/music-512.png")
    check("passes data: through", p("data:image/png;base64,aaa") == "data:image/png;base64,aaa")
    check("passes blob: through", p("blob:http://x/abc") == "blob:http://x/abc")
    check("refuses ftp:", p("ftp://example.com/a.jpg") == "")
    check("refuses empty", p("") == "" and p(None) == "")
    check("refuses overlong URLs", p("https://example.com/" + "a" * 600) == "")


def test_catalog_loaders() -> None:
    print("\n[catalog loaders]")
    podcasts = M._load_podcast_catalog()["podcasts"]
    covers = [p["cover_url"] for p in podcasts if p.get("cover_url")]
    check("podcast catalog has covers", bool(covers), f"{len(podcasts)} podcasts, 0 covers")
    check(
        "every podcast cover is same-origin",
        all(c.startswith(M.ARTWORK_PROXY_PREFIX) for c in covers),
        f"{sum(1 for c in covers if not c.startswith(M.ARTWORK_PROXY_PREFIX))} external of {len(covers)}",
    )
    stations = M._load_radio_catalog()["stations"]
    logos = [s["logo"] for s in stations if s.get("logo")]
    check("radio catalog has logos", bool(logos), f"{len(stations)} stations, 0 logos")
    check(
        "every radio logo is same-origin",
        all(l.startswith(M.ARTWORK_PROXY_PREFIX) for l in logos),
        f"{sum(1 for l in logos if not l.startswith(M.ARTWORK_PROXY_PREFIX))} external of {len(logos)}",
    )


def test_normalisers() -> None:
    print("\n[normalisers]")
    t = M._norm_track({"id": "1", "title": "t", "thumbnail": "https://i.ytimg.com/vi/1/mqdefault.jpg"})
    check(
        "_norm_track proxies thumbnail",
        (t or {}).get("thumb", "").startswith(M.ARTWORK_PROXY_PREFIX),
        str((t or {}).get("thumb")),
    )
    p = M._norm_podcast({"rss_url": "https://example.com/a.xml", "cover": "https://cdn.example.com/a.jpg"})
    check(
        "_norm_podcast proxies cover",
        (p or {}).get("cover", "").startswith(M.ARTWORK_PROXY_PREFIX),
        str((p or {}).get("cover")),
    )


def test_state_normalise() -> None:
    print("\n[state artwork]")
    state = {
        "liked": [{"id": "1", "title": "t", "thumb": "https://i.ytimg.com/vi/1/mqdefault.jpg"}],
        "playlists": [
            {
                "id": "p",
                "tracks": [
                    {"id": "2", "title": "u", "thumb": "https://cdn.example.com/b.jpg"},
                    {"id": "3", "title": "v"},
                ],
            }
        ],
    }
    M._normalise_state_artwork(state)
    check("liked thumb proxied", state["liked"][0]["thumb"].startswith(M.ARTWORK_PROXY_PREFIX))
    check("playlist thumb proxied", state["playlists"][0]["tracks"][0]["thumb"].startswith(M.ARTWORK_PROXY_PREFIX))
    check("track without thumb untouched", "thumb" not in state["playlists"][0]["tracks"][1])


def test_thumb_relay() -> None:
    print("\n[/thumb relay]")
    original = M._open_public_media

    def with_upstream(ctype: str, body: bytes = PNG):
        M._open_public_media = lambda url, range_spec, kind="x": FakeUpstream(ctype, body)

    try:
        with_upstream("image/png")
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/a.png"))
        check("serves the image", resp.status_code == 200 and resp.body == PNG, f"status={resp.status_code}")
        check("content type is image/png", resp.media_type == "image/png", str(resp.media_type))

        # iTunes/CloudFront serve JPEG as the non-standard image/jpg (#109 sweep 502s).
        with_upstream("image/jpg")
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/a.jpg"))
        check(
            "image/jpg alias served as image/jpeg",
            resp.status_code == 200 and resp.media_type == "image/jpeg",
            f"status={resp.status_code} type={resp.media_type}",
        )

        # CloudFront staging / captivate.fm answer real images as octet-stream;
        # magic bytes must win over the generic header (#109).
        with_upstream("application/octet-stream")
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/a.bin"))
        check(
            "octet-stream sniffed as image/png",
            resp.status_code == 200 and resp.media_type == "image/png" and resp.body == PNG,
            f"status={resp.status_code} type={resp.media_type}",
        )

        # SVG logos and favicons are valid <img> artwork (#109 sweep).
        with_upstream("image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"/>')
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/a.svg"))
        check(
            "serves image/svg+xml",
            resp.status_code == 200 and resp.media_type == "image/svg+xml",
            f"status={resp.status_code} type={resp.media_type}",
        )
        with_upstream("image/x-icon", b"\x00\x00\x01\x00" + b"0" * 32)
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/a.ico"))
        check(
            "serves image/x-icon",
            resp.status_code == 200 and resp.media_type == "image/x-icon",
            f"status={resp.status_code} type={resp.media_type}",
        )

        # Dead upstream (404) → neutral placeholder, never an error status (#109).
        import urllib.error

        def _raise_404(url, range_spec, kind="x"):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # pyright: ignore[reportArgumentType]

        M._open_public_media = _raise_404
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/gone.png"))
        check(
            "404 degrades to placeholder",
            resp.status_code == 200
            and resp.body == M._THUMB_PLACEHOLDER
            and resp.headers.get("cache-control") == "no-store",
            f"status={resp.status_code} cache={resp.headers.get('cache-control')}",
        )

        # Non-image body (HTML error page) → placeholder, not a relayed page.
        with_upstream("text/html", b"<html>oops</html>")
        resp = asyncio.run(M.thumb(url="https://cdn.example.com/page"))
        check(
            "non-image degrades to placeholder",
            resp.status_code == 200 and resp.body == M._THUMB_PLACEHOLDER,
            f"status={resp.status_code}",
        )

        # The real SSRF guard still refuses private targets before any fetch;
        # the refusal surfaces as the placeholder so windows stay console-clean.
        # Restore the real opener first — the 404 fake above would otherwise
        # answer this call and never exercise the guard (#109).
        M._open_public_media = original
        resp = asyncio.run(M.thumb(url="http://127.0.0.1/a.png"))
        check(
            "private target degrades to placeholder",
            resp.status_code == 200 and resp.body == M._THUMB_PLACEHOLDER,
            f"status={resp.status_code}",
        )
    finally:
        M._open_public_media = original


def test_podcast_feed_rewrite() -> None:
    print("\n[/podcast-feed rewrite]")
    fake = {
        "title": "T",
        "description": "d",
        "cover_url": "https://cdn.example.com/a.jpg",
        "episodes": [{"title": "e1", "thumb": "https://cdn.example.com/e1.jpg"}],
    }
    original_fetch = M._fetch_feed_sync
    original_dns = M.socket.getaddrinfo
    M._fetch_feed_sync = lambda url, limit: fake
    M.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))]
    try:
        out = asyncio.run(M.podcast_feed(url="https://feeds.example.com/a.xml", limit=5))
        check("feed cover proxied", out["cover_url"].startswith(M.ARTWORK_PROXY_PREFIX), str(out.get("cover_url")))
        check(
            "episode thumb proxied",
            out["episodes"][0]["thumb"].startswith(M.ARTWORK_PROXY_PREFIX),
            str(out["episodes"][0].get("thumb")),
        )
    finally:
        M._fetch_feed_sync = original_fetch
        M.socket.getaddrinfo = original_dns


def main() -> int:
    test_proxy_artwork_unit()
    test_catalog_loaders()
    test_normalisers()
    test_state_normalise()
    test_thumb_relay()
    test_podcast_feed_rewrite()

    failed = [row for row in _results if not row[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
