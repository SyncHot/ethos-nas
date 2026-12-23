#!/usr/bin/env python3
"""Regression guard for /api/music/stream format selection (#388).

YouTube's web_music/web_embedded clients expose progressive format 18
(protocol=https) next to HLS m3u8_native formats. The stream selector must
prefer direct HTTP(S) media and resolve_stream must refuse to cache/serve an
HLS playlist as audio/mp4 (``<audio>`` stops silently on #EXTM3U).
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-music-format-"))

from fastapi import HTTPException  # noqa: E402

from backend.services import ytdlp_service  # noqa: E402


class MusicStreamFormatTest(unittest.TestCase):
    def test_stream_format_requires_direct_http_protocol(self):
        tokens = [part.strip() for part in ytdlp_service.STREAM_FORMAT.split("/") if part.strip()]
        self.assertTrue(tokens)
        self.assertIn("protocol=https", ytdlp_service.STREAM_FORMAT)
        self.assertIn("protocol=http", ytdlp_service.STREAM_FORMAT)
        for token in tokens:
            self.assertIn("protocol=", token, f"selector fallback without protocol: {token!r}")
        self.assertNotIn("bestaudio[ext=m4a]/bestaudio/best", ytdlp_service.STREAM_FORMAT)

    def test_resolve_stream_rejects_hls_playlist(self):
        original = ytdlp_service.resolve
        ytdlp_service.stream_cache.clear()
        ytdlp_service.resolve = lambda video_id, fmt=None: {
            "id": video_id,
            "title": "HLS test",
            "ext": "mp4",
            "url": "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/id/abc",
        }
        try:
            with self.assertRaises(HTTPException) as ctx:
                ytdlp_service.resolve_stream("hls-video")
            self.assertEqual(ctx.exception.status_code, 502)
            self.assertIn("HLS", ctx.exception.detail)
            self.assertNotIn("hls-video", ytdlp_service.stream_cache)
        finally:
            ytdlp_service.resolve = original
            ytdlp_service.stream_cache.clear()

    def test_resolve_stream_caches_direct_https_media(self):
        original = ytdlp_service.resolve
        ytdlp_service.stream_cache.clear()
        ytdlp_service.resolve = lambda video_id, fmt=None: {
            "id": video_id,
            "title": "direct test",
            "ext": "mp4",
            "url": "https://rr1---sn-test.googlevideo.com/videoplayback?expire=1",
        }
        try:
            url, ctype = ytdlp_service.resolve_stream("direct-video")
            self.assertIn("/videoplayback", url)
            self.assertEqual(ctype, "audio/mp4")
            self.assertIn("direct-video", ytdlp_service.stream_cache)
        finally:
            ytdlp_service.resolve = original
            ytdlp_service.stream_cache.clear()


if __name__ == "__main__":
    unittest.main()
