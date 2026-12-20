"""Live fMP4 transcode pipe for the Videos app (ethos-nas#196).

The Files app (``services/transcode.py``) and the Videos app need different
transcode models and deliberately keep separate implementations:

* **Files** — batch job with a disk cache: ffmpeg writes H.264 ≤1080p under
  ``<DATA_DIR>/transcodes``, clients poll ``/transcode-status`` and then stream
  the cached file with HTTP Range support.
* **Videos** — on-demand live pipe: fragmented MP4 is piped straight into the
  response (nothing touches disk), seeking re-requests with a new ``t``, and
  hardware encoding/decoding is resolved per file at request time.

Unifying the two would regress one of them, so the shared layer is
``services/video_engine.py`` (the command builder, bitrates, limiter) plus this
module for the live-pipe plumbing. Both routers stay thin: ``files.py``
delegates to ``services/transcode.py``, ``video_station.py`` delegates here.

Extracted from ``routers/video_station.py`` (#196, split of #25); the router
keeps only request handling (path scope, probe cache, playback mode/quality
resolution) and calls :func:`stream`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
import time
from collections import deque

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from backend.config import settings
from backend.services import child_limits, shutdown_state, video_engine

logger = logging.getLogger("ethos-nas.services.video_transcode")


async def _drain_stderr(stream, sink: deque) -> None:
    while True:
        chunk = await stream.read(1 << 16)
        if not chunk:
            break
        sink.append(chunk)


async def stream(
    *,
    ffmpeg_bin: str,
    abs_path: str,
    info: dict,
    start: float,
    mode: str,
    track_idx: int,
    quality: str,
    audio_bitrate: str,
    acodec: str,
    engine,
    hardware_decode_pref: bool = True,
) -> StreamingResponse:
    """Resolve the encoder, build the ffmpeg command and stream live fMP4.

    ``engine`` is the caller's :class:`video_engine.HardwareProbe` (injected so
    tests can swap it). Raises HTTPException 429 when the transcoder is busy
    and 502 when ffmpeg cannot be spawned — same contract as the old in-router
    implementation.
    """
    engine_status = await engine.status()
    encoder = engine_status.get("encoder") if mode == "transcode" else None
    decode_hw = False
    if mode == "transcode" and encoder and hardware_decode_pref:
        decode_hw, _decode_reason = await engine.can_decode_hw(
            abs_path,
            info,
            encoder,
            engine_status.get("device"),
        )
    cmd = video_engine.build_transcode_cmd(
        ffmpeg_bin,
        abs_path,
        info,
        start,
        encoder,
        mode,
        track_idx,
        quality,
        audio_bitrate,
        decode_hw=decode_hw,
        device=engine_status.get("device"),
        loglevel=settings.FFMPEG_LOGLEVEL,
        acodec=acodec,
    )
    hw_tag = encoder or "none"
    decode_tag = "hw" if decode_hw else "sw"
    logger.info(
        "Transcode start | mode=%s hw=%s decode=%s track=%d q=%s acodec=%s input=%s t=%.2f\ncmd: %s",
        mode,
        hw_tag,
        decode_tag,
        track_idx,
        quality,
        acodec,
        abs_path,
        start,
        shlex.join(cmd),
    )

    if not await video_engine.LIMITER.acquire(timeout=5.0):
        raise HTTPException(
            status_code=429, detail="Transcoder is busy — try again in a moment", headers={"Retry-After": "5"}
        )

    try:
        proc = await asyncio.create_subprocess_exec(
            *child_limits.wrap(cmd, mem_mb=settings.CHILD_RENDER_MEM_LIMIT_MB),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:
        await video_engine.LIMITER.release()
        logger.error("Transcode spawn failed | input=%s: %s", abs_path, exc)
        raise HTTPException(status_code=502, detail=f"Could not start transcode: {exc}") from exc

    async def _stream():
        err_tail = deque(maxlen=64)  # 16 KiB chunks → ≤1 MiB of stderr kept
        drain: asyncio.Task | None = None
        t0 = time.monotonic()
        try:
            if proc.stdout is not None and proc.stderr is not None:
                drain = asyncio.create_task(_drain_stderr(proc.stderr, err_tail))
                while True:
                    chunk = await proc.stdout.read(1 << 16)
                    if not chunk:
                        break
                    if shutdown_state.is_set():
                        break  # unit stopping — close the body, kill ffmpeg below
                    yield chunk
                await proc.wait()
        finally:
            if drain is not None:
                drain.cancel()
            if proc.returncode is None:  # client went away → kill ffmpeg
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await proc.wait()
            await video_engine.LIMITER.release()
            tail = b"".join(err_tail).decode("utf-8", "replace")[-2000:]
            elapsed = time.monotonic() - t0
            if proc.returncode == 0:
                logger.info(
                    "Transcode done | mode=%s hw=%s decode=%s input=%s elapsed=%.1fs",
                    mode,
                    hw_tag,
                    decode_tag,
                    abs_path,
                    elapsed,
                )
            elif proc.returncode is None or proc.returncode < 0:
                # Killed by us — the client disconnected (seek/close). Normal.
                logger.info(
                    "Transcode stopped (client gone) | mode=%s hw=%s decode=%s input=%s elapsed=%.1fs",
                    mode,
                    hw_tag,
                    decode_tag,
                    abs_path,
                    elapsed,
                )
            else:
                logger.error(
                    "Transcode FAILED | mode=%s hw=%s decode=%s input=%s rc=%s elapsed=%.1f\n--- stderr ---\n%s",
                    mode,
                    hw_tag,
                    decode_tag,
                    abs_path,
                    proc.returncode,
                    elapsed,
                    tail or "(empty)",
                )

    return StreamingResponse(
        _stream(),
        media_type="video/mp4",
        headers={
            "Cache-Control": "no-store",
            "X-Ethos-Mode": mode,
            "X-Ethos-Encoder": hw_tag,
            "X-Ethos-Decode": decode_tag,
        },
    )
