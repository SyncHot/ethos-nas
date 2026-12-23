"""Regression test for ethos-nas#384 — playSrc routes podcast enclosures via NAS proxy.

The /music PWA CSP only allows `media-src 'self' blob: ...`; a bare podcast CDN
URL was blocked by the browser. `playSrc` must therefore wrap external audio
enclosures in `/api/music/episode-audio?url=...` (and append the JWT), while
YouTube tracks keep using `/api/music/stream` and live radio stays live.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_JS = ROOT / "frontend" / "static" / "music" / "api.js"


class MusicPlaySrcTest(unittest.TestCase):
    def test_podcast_enclosure_goes_through_nas_proxy(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = """
globalThis.localStorage = { getItem: () => 'test-jwt-token' };
const mod = await import(process.argv[1]);
const out = {
  podcast: mod.playSrc({id: 'ep1', is_episode: true, file_url: 'https://cdn.example.com/a.mp3'}),
  yt: mod.playSrc({id: 'abc123'}),
  local: mod.playSrc({file_url: '/api/music/library-file?name=a.mp3'}),
  radio: mod.playSrc({id: 'r1', is_live: true, file_url: 'https://radio.example.com/stream'}),
};
console.log(JSON.stringify(out));
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script, str(API_JS)],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(
            out["podcast"],
            "/api/music/episode-audio?url=https%3A%2F%2Fcdn.example.com%2Fa.mp3&token=test-jwt-token",
        )
        self.assertEqual(
            out["yt"],
            "/api/music/stream?video_id=abc123&token=test-jwt-token",
        )
        self.assertEqual(
            out["local"],
            "/api/music/library-file?name=a.mp3&token=test-jwt-token",
        )
        self.assertEqual(out["radio"], "https://radio.example.com/stream")


if __name__ == "__main__":
    unittest.main()
