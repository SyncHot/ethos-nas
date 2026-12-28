#!/usr/bin/env python3
"""Regression guard for fast music playback (#731).

Two mechanisms keep "search → click → audible" short without downloading
anything anywhere:

- **warm → cache**: ``GET /api/music/resolve`` (the PWA warm-up call) resolves
  in the playback format and populates ``stream_cache``, so the next
  ``/api/music/stream`` for the same video is a cache hit instead of a second
  yt-dlp extraction;
- **single-flight**: concurrent resolves of one video share a single engine
  call (warm-up racing with a click, or the proxy retry, must not stack
  duplicate extractions — duplicate work multiplies YouTube bot-checks).

Runs entirely in-process (no server, no network): the engine call is faked.

    .venv/bin/python tests/test_music_resolve_warm.py
"""

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Importing the routers registers JSON stores — keep them out of backend/data/.
os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-music-warm-"))

from fastapi import HTTPException  # noqa: E402

from backend.services import ytdlp_service  # noqa: E402

DIRECT_URL = "https://rr1---sn-test.googlevideo.com/videoplayback?expire=1"


def _info(video_id: str) -> dict:
    return {
        "id": video_id,
        "title": f"Track {video_id}",
        "artist": "Tester",
        "duration": 123,
        "thumbnail": "",
        "url": DIRECT_URL,
        "ext": "mp4",
    }


class MusicResolveWarmTest(unittest.TestCase):
    def setUp(self):
        self._original_resolve = ytdlp_service.resolve
        ytdlp_service.stream_cache.clear()
        ytdlp_service._inflight.clear()

    def tearDown(self):
        ytdlp_service.resolve = self._original_resolve
        ytdlp_service.stream_cache.clear()
        ytdlp_service._inflight.clear()

    def test_warm_resolve_populates_stream_cache_with_playback_format(self):
        """The /resolve warm-up call must leave a usable stream-cache entry."""
        calls: list[tuple[str, str | None]] = []

        def fake_resolve(video_id, fmt=None):
            calls.append((video_id, fmt))
            return _info(video_id)

        ytdlp_service.resolve = fake_resolve
        info = asyncio.run(ytdlp_service.resolve_any("warmvid", None))

        self.assertEqual(info["url"], DIRECT_URL)          # response shape unchanged
        self.assertEqual(calls, [("warmvid", ytdlp_service.STREAM_FORMAT)])
        self.assertIn("warmvid", ytdlp_service.stream_cache)  # warm → cache (#731)

        # Playback now hits the cache — no second engine call.
        url, ctype = ytdlp_service.resolve_stream("warmvid")
        self.assertEqual(url, DIRECT_URL)
        self.assertEqual(ctype, "audio/mp4")
        self.assertEqual(len(calls), 1)

    def test_concurrent_resolves_share_one_engine_call(self):
        """Four simultaneous resolves of one video = one extraction (#731)."""
        calls: list[str] = []
        gate = threading.Event()

        def slow_resolve(video_id, fmt=None):
            calls.append(video_id)
            gate.wait(5)  # hold the leader while the waiters pile up
            return _info(video_id)

        ytdlp_service.resolve = slow_resolve
        results: list[tuple] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(ytdlp_service.resolve_stream("sfvid"))
            except BaseException as exc:  # noqa: BLE001 — reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        time.sleep(0.3)  # let every worker reach the flight before releasing
        gate.set()
        for thread in threads:
            thread.join(5)

        self.assertEqual(calls, ["sfvid"], "engine must be called exactly once")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(ytdlp_service._inflight, {}, "flight bookkeeping must not leak")

    def test_different_videos_resolve_independently(self):
        """Single-flight is per video — two tracks still resolve in parallel."""
        calls: list[str] = []
        gate = threading.Event()

        def slow_resolve(video_id, fmt=None):
            calls.append(video_id)
            gate.wait(5)
            return _info(video_id)

        ytdlp_service.resolve = slow_resolve
        threads = [
            threading.Thread(target=lambda vid=vid: ytdlp_service.resolve_stream(vid), daemon=True)
            for vid in ("video-a", "video-b")
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        gate.set()
        for thread in threads:
            thread.join(5)

        self.assertEqual(sorted(calls), ["video-a", "video-b"])

    def test_waiters_share_leader_failure_and_flight_is_cleaned(self):
        """A failed resolve surfaces the same error to every waiter (#731)."""
        calls: list[str] = []
        gate = threading.Event()

        def failing_resolve(video_id, fmt=None):
            calls.append(video_id)
            gate.wait(5)  # hold the leader so the waiters pile up first
            raise HTTPException(status_code=502, detail="Silnik muzyczny: bot check")

        ytdlp_service.resolve = failing_resolve
        errors: list[BaseException] = []

        def worker():
            try:
                ytdlp_service.resolve_stream("badvid")
            except BaseException as exc:  # noqa: BLE001 — collected for asserts
                errors.append(exc)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        gate.set()
        for thread in threads:
            thread.join(5)

        self.assertEqual(len(calls), 1, "one engine call, shared failure")
        self.assertEqual(len(errors), 3)
        self.assertTrue(all(isinstance(exc, HTTPException) and exc.status_code == 502 for exc in errors))
        self.assertNotIn("badvid", ytdlp_service.stream_cache)
        self.assertEqual(ytdlp_service._inflight, {}, "failed flight must be removed")

        # A later resolve starts a fresh flight (no poisoned bookkeeping).
        ytdlp_service.resolve = lambda video_id, fmt=None: _info(video_id)
        url, _ctype = ytdlp_service.resolve_stream("badvid")
        self.assertEqual(url, DIRECT_URL)


if __name__ == "__main__":
    unittest.main()