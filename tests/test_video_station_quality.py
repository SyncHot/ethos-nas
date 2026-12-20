#!/usr/bin/env python3
"""Per-user playback quality preset for Videos (#161).

Covers the three acceptance criteria:
1. A user's default quality preset persists across sessions (json_store on
   disk, per-user isolation) and is applied by the playback pipeline without
   an explicit `q=` (/transcode, /hls payload model, /info).
2. Invalid/missing values fall back to `balanced`.
3. Persistence schema stays whitelisted (_sanitize_options) so a corrupt
   store can never leak an unknown preset into ffmpeg arguments.

Standalone script (no pytest): boots nothing, points ETHOS_DATA_DIR at a temp
dir before importing the router, and drives the async endpoint functions
directly under `path_scope.system_scope()` identities with the probe/engine/
ffmpeg-builder monkeypatched — no real ffmpeg run needed.
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ethos-video-quality-test-")
os.environ["ETHOS_DATA_DIR"] = os.path.join(_TMP, "data")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.routers import video_station as vs  # noqa: E402
from backend.services import path_scope, video_library  # noqa: E402

_passed = 0
_failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"[PASS] {name}")
    else:
        _failed += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


# ── monkeypatch harness for the endpoint-level checks ────────────────────────

captured: dict = {}


class _FakeEngine:
    async def status(self, refresh: bool = False) -> dict:
        return {"encoder": None, "device": None}

    def cached_status(self) -> dict:
        return {}


def _install_fakes(sample: Path) -> None:
    """Replace probe/engine/ffmpeg-builder so /transcode resolves quality
    without running ffmpeg; the fake builder records the resolved preset."""

    async def fake_probe(_path: str) -> dict:
        return {"duration": 60.0, "video_codec": "hevc", "audio_codec": "ac3", "width": 1920, "height": 1080}

    def fake_build(ffmpeg_bin, abs_path, info, start, hw, mode, track_idx, quality, audio_bitrate, **kwargs):
        captured["quality"] = quality
        captured["mode"] = mode
        return [sys.executable, "-c", "pass"]  # exits 0 immediately

    # #195: probe lives in the library service now — patch it there.
    video_library.probe = fake_probe
    vs._playback_mode = lambda info, abs_path: "transcode"
    vs._ENGINE = _FakeEngine()
    vs.video_engine.build_transcode_cmd = fake_build
    if not vs.FFMPEG_BIN:
        vs.FFMPEG_BIN = "/usr/bin/true"  # endpoint gate only; builder is faked


def main() -> int:
    sample = Path(_TMP, "media", "Movie.2021.mkv")
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(b"\x00" * 64)

    # ── 1. whitelist sanitisation (schema guard) ────────────────────────────
    check(
        "sanitize keeps a valid quality preset",
        vs._sanitize_options({"quality": "fast"})["quality"] == "fast",
    )
    check(
        "sanitize maps an invalid quality to the balanced default",
        vs._sanitize_options({"quality": "ultra"})["quality"] == "balanced",
    )
    check(
        "default config ships balanced",
        vs.DEFAULT_CONFIG["options"]["quality"] == "balanced",
    )

    # ── 2. persistence + resolution per user ────────────────────────────────
    with path_scope.system_scope("quality-alice", "admin"):
        # Fresh account: no stored preference → balanced.
        check("missing preset resolves to balanced", vs._resolve_playback_quality(None) == "balanced")
        check(
            "invalid explicit q falls back to the stored default", vs._resolve_playback_quality("ultra") == "balanced"
        )

        cfg = json.loads(json.dumps(vs.DEFAULT_CONFIG))
        cfg["options"]["quality"] = "high"
        vs._save_config(cfg)
        # _load_config reads the file every time → this is a real disk round-trip.
        check("saved preset persists on disk", vs._load_config()["options"]["quality"] == "high")
        check("missing q applies the saved preset", vs._resolve_playback_quality(None) == "high")
        check("explicit valid q wins over the saved preset", vs._resolve_playback_quality("fast") == "fast")

        store_path = vs._config_store()._path
        on_disk = json.loads(store_path.read_text(encoding="utf-8"))
        check(
            "store file carries schema + quality",
            on_disk.get("schema") == vs.CONFIG_SCHEMA and on_disk["options"]["quality"] == "high",
        )

        # Corrupt/invalid stored value → balanced (load-time sanitisation).
        vs._config_store().save({"schema": vs.CONFIG_SCHEMA, "options": {"quality": "ultra"}})
        check("corrupt stored preset resolves to balanced", vs._resolve_playback_quality(None) == "balanced")

    with path_scope.system_scope("quality-bob", "admin"):
        check("preset is per-user (bob unaffected by alice)", vs._resolve_playback_quality(None) == "balanced")

    # ── 3. pipeline application: /transcode without q= ──────────────────────
    _install_fakes(sample)

    async def run() -> None:
        with path_scope.system_scope("quality-alice", "admin"):
            cfg = json.loads(json.dumps(vs.DEFAULT_CONFIG))
            cfg["options"]["quality"] = "high"
            vs._save_config(cfg)

            captured.clear()
            resp = await vs.transcode(path=str(sample), t=0.0, a=0, q=None, acodec="aac")
            async for _ in resp.body_iterator:  # drain so the fake child is reaped
                pass
            check("/transcode without q applies the saved preset", captured.get("quality") == "high", str(captured))

            captured.clear()
            resp = await vs.transcode(path=str(sample), t=0.0, a=0, q="fast", acodec="aac")
            async for _ in resp.body_iterator:
                pass
            check("/transcode explicit q still wins", captured.get("quality") == "fast", str(captured))

            captured.clear()
            resp = await vs.transcode(path=str(sample), t=0.0, a=0, q="ultra", acodec="aac")
            async for _ in resp.body_iterator:
                pass
            check(
                "/transcode invalid q falls back to the saved preset", captured.get("quality") == "high", str(captured)
            )

        with path_scope.system_scope("quality-bob", "admin"):
            captured.clear()
            resp = await vs.transcode(path=str(sample), t=0.0, a=0, q=None, acodec="aac")
            async for _ in resp.body_iterator:
                pass
            check(
                "/transcode without stored preset uses balanced", captured.get("quality") == "balanced", str(captured)
            )

        # /info reports the effective preset for clients building URLs.
        with path_scope.system_scope("quality-alice", "admin"):
            result = await vs.info(path=str(sample))
            check(
                "/info returns the effective quality preset",
                result["info"].get("quality") == "high",
                str(result.get("info", {}).get("quality")),
            )

        # HlsRequest model: q is optional and defaults to None (server-resolved).
        payload = vs.HlsRequest(path=str(sample))
        check("HlsRequest.q defaults to None (account default applies)", payload.q is None)

    asyncio.run(run())

    print(f"\n{_passed} passed, {_failed} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
