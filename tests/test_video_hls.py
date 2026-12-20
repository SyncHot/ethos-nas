#!/usr/bin/env python3
"""HLS session checks: real ffmpeg start/stop, owner isolation, token rewrite."""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ethos-video-hls-test-")
_TMP_DATA = os.path.join(_TMP, "data")
os.environ["ETHOS_DATA_DIR"] = _TMP_DATA

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services import video_engine as ve  # noqa: E402
from backend.services import video_hls  # noqa: E402
from backend.services.video_library import ffprobe_sync as _ffprobe_sync  # noqa: E402 (#195 moved it out of the router)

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


def make_sample(path: str) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=duration=8:size=320x180:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=8",
        "-c:v",
        "libx265",
        "-preset",
        "ultrafast",
        "-x265-params",
        "log-level=error",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        print(proc.stderr[-800:])
    return proc.returncode == 0 and os.path.isfile(path)


async def run() -> int:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        print("[SKIP] ffmpeg/ffprobe not installed")
        return 0

    sample = os.path.join(_TMP, "sample.mkv")
    if not make_sample(sample):
        print("[SKIP] could not generate the HEVC sample")
        return 0

    info = _ffprobe_sync(sample)
    mode = ve.select_playback_mode(info, sample)
    check("HEVC sample needs transcode", mode == "transcode", mode)
    tracks = info.get("audio_tracks") or []
    check("probe reports the audio channel layout", bool(tracks) and "channel_layout" in tracks[0], str(tracks))

    probe = ve.HardwareProbe(ffmpeg, ffprobe)
    status = await probe.status()
    print(f"[INFO] encoder={status.get('encoder')} decode={status.get('decode')}")
    decode_hw = False
    if status.get("encoder"):
        decode_hw, _ = await probe.can_decode_hw(sample, info, status.get("encoder"), status.get("device"))

    limiter = ve.TranscodeLimiter(2)
    mgr = video_hls.HlsManager(limiter=limiter, start_timeout=25)
    try:
        session = await mgr.start(
            "alice",
            sample,
            lambda out_dir: ve.build_hls_cmd(
                ffmpeg,
                sample,
                info,
                0.0,
                status.get("encoder"),
                mode,
                0,
                "balanced",
                "128k",
                out_dir,
                decode_hw=decode_hw,
                device=status.get("device"),
                list_size=4,
            ),
            mode=mode,
            encoder=status.get("encoder"),
            decode_hw=decode_hw,
        )
        playlist = session.playlist.read_text(encoding="utf-8")
        check("playlist is written", playlist.startswith("#EXTM3U"), playlist[:100])
        check("playlist has an init segment", "#EXT-X-MAP" in playlist, playlist[:200])
        segments = sorted(session.directory.glob("seg*.m4s"))
        check("at least one media segment exists", bool(segments))
        if segments:
            check("segment is non-empty", segments[0].stat().st_size > 0)
        check("other users cannot see the session", await mgr.get(session.sid, "bob") is None)
        check("owner can see the session", await mgr.get(session.sid, "alice") is not None)

        failed_second = False
        try:
            await mgr.start(
                "alice",
                sample,
                lambda out_dir: ve.build_hls_cmd(
                    ffmpeg,
                    sample,
                    info,
                    0.0,
                    status.get("encoder"),
                    mode,
                    0,
                    "balanced",
                    "128k",
                    out_dir,
                    decode_hw=False,
                    device=status.get("device"),
                ),
                mode=mode,
                encoder=status.get("encoder"),
            )
        except video_hls.HlsLimitError:
            failed_second = True
        check("per-user session cap is enforced", failed_second)

        tokenized = video_hls.rewrite_playlist(playlist, "abc")
        check("token rewrite reaches segments", "seg00000.m4s?token=abc" in tokenized, tokenized[:300])
        check("other users cannot stop the session", not await mgr.stop(session.sid, "bob"))
        check("owner can stop the session", await mgr.stop(session.sid, "alice"))
        check("session directory is removed", not session.directory.exists())
    finally:
        await mgr.stop_all()

    # After a stop, the transcode slot must be reusable.
    check("limiter slot released after stop", await limiter.acquire(timeout=0.2))
    await limiter.release()

    # Two clicks used to start two sessions for one user before either was
    # registered; the reservation must make concurrent starts serialise.
    limiter2 = ve.TranscodeLimiter(3)
    mgr2 = video_hls.HlsManager(limiter=limiter2, start_timeout=25)

    def factory(out_dir: str) -> list[str]:
        return ve.build_hls_cmd(
            ffmpeg,
            sample,
            info,
            0.0,
            status.get("encoder"),
            mode,
            0,
            "balanced",
            "128k",
            out_dir,
            decode_hw=False,
            device=status.get("device"),
            list_size=4,
        )

    try:
        results = await asyncio.gather(
            *[mgr2.start("carol", sample, factory, mode=mode, encoder=status.get("encoder")) for _ in range(3)],
            return_exceptions=True,
        )
        started = [r for r in results if isinstance(r, video_hls.HlsSession)]
        refused = [r for r in results if isinstance(r, video_hls.HlsLimitError)]
        check(
            "concurrent starts honour the per-user cap",
            len(started) == 1 and len(refused) == 2,
            f"started={len(started)} refused={len(refused)}",
        )

        if started:
            session2 = started[0]
            session2.process.kill()
            for _ in range(30):
                await asyncio.sleep(0.1)
                if session2.failed:
                    break
            check("dead encoder is flagged on the session", session2.failed)
            check("failure detail names the exit code", "rc=" in session2.failure_detail(), session2.failure_detail())
            check("dead session stays visible for a 410", await mgr2.get(session2.sid, "carol") is not None)
    finally:
        await mgr2.stop_all()

    # A player closed without its stop request (force-killed PWA) must not block
    # the next movie for the full idle TTL: a start after ``replace_idle`` takes
    # over the caller's own stale session, while one still fetching is refused.
    limiter3 = ve.TranscodeLimiter(3)
    mgr3 = video_hls.HlsManager(limiter=limiter3)
    try:
        first = await mgr3.start("dave", sample, factory, mode=mode, encoder=status.get("encoder"))
        still_playing = False
        try:
            await mgr3.start("dave", sample, factory, mode=mode, encoder=status.get("encoder"))
        except video_hls.HlsLimitError:
            still_playing = True
        check("a session still fetching blocks a second start", still_playing)

        first.last_access -= mgr3.replace_idle + 5
        second = await mgr3.start("dave", sample, factory, mode=mode, encoder=status.get("encoder"))
        check("an idle session is replaced instead of 429", second is not first and second.owner == "dave")
        check("the replaced session is no longer visible", await mgr3.get(first.sid, "dave") is None)
        check("the replaced encoder was stopped", first.process.returncode is not None)
    finally:
        await mgr3.stop_all()
    return 0


def main() -> int:
    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{_passed} passed, {_failed} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
