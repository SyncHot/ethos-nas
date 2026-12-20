"""Bounded HLS sessions for Video Station.

ffmpeg writes short fMP4 HLS segments into a per-session temp directory while
reading the source in real time (`-re`). The playlist keeps a small sliding
window and deletes old segments, so disk use stays bounded. Sessions are owned
by the authenticated user, expire after inactivity and are killed on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from backend.config import settings
from backend.services import task_registry, video_engine
from backend.services.video_engine import LIMITER, TranscodeLimiter

logger = logging.getLogger("ethos-nas.services.video_hls")

MAX_SESSIONS = 2
MAX_PER_USER = 1
IDLE_TTL = 120.0
# A player killed without its stop request (force-closed PWA, dropped pagehide
# beacon) leaves a session holding the per-user slot until the idle sweep. A
# new start may replace the caller's own session once it stopped fetching;
# a stream still playing elsewhere keeps its slot and is refused as before.
REPLACE_IDLE = 15.0
DIR_TTL = 600.0
FAILED_TTL = 30.0
START_TIMEOUT = 15.0
SEGMENT_NAME = re.compile(r"^(init\.mp4|seg\d{5}\.m4s)$")
_MAP_URI = re.compile(r'(URI=")([^"]+)(")')


class HlsError(Exception):
    """Base class for HLS session failures."""


class HlsLimitError(HlsError):
    """No session slot is available right now."""


class HlsStartError(HlsError):
    """ffmpeg did not produce a playable playlist."""


@dataclass
class HlsSession:
    sid: str
    owner: str
    path: str
    directory: Path
    playlist: Path
    process: asyncio.subprocess.Process
    mode: str
    encoder: str | None
    decode_hw: bool
    created_at: float
    last_access: float
    stderr: deque = field(default_factory=lambda: deque(maxlen=64))
    drain_task: asyncio.Task | None = None
    watch_task: asyncio.Task | None = None
    limiter_held: bool = True
    stopping: bool = False
    failed: bool = False
    failure_reason: str = ""

    def tail(self, limit: int = 2000) -> str:
        """Ostatnie linie stderr BEZ szumu libva.

        `libva info: …` potrafi zająć cały bufor (200+ znaków na każdą sesję
        VAAPI) i wtedy w logu zostaje wyłącznie „va_openDriver() returns 0",
        a prawdziwy błąd ffmpeg jest ucięty — dokładnie tak zginął powód
        fallbacku na libx264 przy pliku XviD (2026-11-27).
        """
        text = b"".join(self.stderr).decode("utf-8", "replace")
        keep = [ln for ln in text.splitlines() if "libva" not in ln and ln.strip()]
        return "\n".join(keep)[-limit:]

    def failure_detail(self) -> str:
        """Short, user-safe reason for a session whose encoder died."""
        reason = self.failure_reason or "Encoder exited"
        tail = self.tail(600)
        return f"{reason}: {tail}" if tail else reason


class HlsManager:
    def __init__(
        self,
        limiter: TranscodeLimiter = LIMITER,
        *,
        max_sessions: int = MAX_SESSIONS,
        max_per_user: int = MAX_PER_USER,
        idle_ttl: float = IDLE_TTL,
        dir_ttl: float = DIR_TTL,
        start_timeout: float = START_TIMEOUT,
        replace_idle: float = REPLACE_IDLE,
    ):
        self.limiter = limiter
        self.max_sessions = max_sessions
        self.max_per_user = max_per_user
        self.idle_ttl = idle_ttl
        self.replace_idle = replace_idle
        self.dir_ttl = dir_ttl
        self.start_timeout = start_timeout
        self._sessions: dict[str, HlsSession] = {}
        self._reserved: dict[str, int] = {}
        self._lock: asyncio.Lock | None = None
        self._sweeper: asyncio.Task | None = None

    def _ensure_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def base_dir(self) -> Path:
        path = settings.DATA_DIR / "video_hls"
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def start(
        self,
        owner: str,
        abs_path: str,
        cmd_factory: Callable[[str], list[str]],
        *,
        mode: str,
        encoder: str | None,
        decode_hw: bool = False,
    ) -> HlsSession:
        lock = self._ensure_lock()
        replaced: list[HlsSession] = []
        async with lock:
            self._prune_locked()
            # Count starts that are still preparing a playlist: two clicks used
            # to slip past MAX_PER_USER before either session was registered.
            inflight = sum(self._reserved.values())
            owner_inflight = self._reserved.get(owner, 0)
            if owner_inflight < self.max_per_user:
                now = time.monotonic()
                replaced = [
                    s for s in self._sessions.values() if s.owner == owner and now - s.last_access >= self.replace_idle
                ]
                for session in replaced:
                    self._sessions.pop(session.sid, None)
            if len(self._sessions) + inflight >= self.max_sessions:
                raise HlsLimitError("Too many active video streams — stop one and retry")
            if sum(1 for s in self._sessions.values() if s.owner == owner) + owner_inflight >= self.max_per_user:
                raise HlsLimitError("You already have an active video stream")
            self._reserved[owner] = owner_inflight + 1
        for session in replaced:
            logger.info("HLS session replaced | id=%s owner=%s", session.sid, owner)
            await self._terminate(session, remove=True)
        try:
            return await self._start_reserved(
                owner,
                abs_path,
                cmd_factory,
                mode=mode,
                encoder=encoder,
                decode_hw=decode_hw,
            )
        finally:
            async with lock:
                left = self._reserved.get(owner, 0) - 1
                if left > 0:
                    self._reserved[owner] = left
                else:
                    self._reserved.pop(owner, None)

    async def _start_reserved(
        self,
        owner: str,
        abs_path: str,
        cmd_factory: Callable[[str], list[str]],
        *,
        mode: str,
        encoder: str | None,
        decode_hw: bool,
    ) -> HlsSession:
        lock = self._ensure_lock()
        if not await self.limiter.acquire(timeout=5.0):
            raise HlsLimitError("Transcoder is busy — try again in a moment")

        sid = uuid.uuid4().hex
        directory = self.base_dir() / sid
        try:
            directory.mkdir(parents=True, exist_ok=False)
            cmd = cmd_factory(str(directory))
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            shutil.rmtree(directory, ignore_errors=True)
            await self.limiter.release()
            logger.error("HLS start failed | input=%s: %s", abs_path, exc, exc_info=True)
            raise HlsStartError(f"Could not start stream: {exc}") from exc

        now = time.monotonic()
        session = HlsSession(
            sid=sid,
            owner=owner,
            path=abs_path,
            directory=directory,
            playlist=directory / "index.m3u8",
            process=proc,
            mode=mode,
            encoder=encoder,
            decode_hw=decode_hw,
            created_at=now,
            last_access=now,
        )
        session.drain_task = asyncio.create_task(self._drain(session))
        try:
            await self._wait_playlist(session)
        except HlsStartError:
            await self._terminate(session, remove=True)
            raise

        session.watch_task = task_registry.spawn(
            self._watch(session),
            name=f"video-hls-watch-{sid}",
        )
        async with lock:
            self._sessions[sid] = session
        self._ensure_sweeper()
        logger.info(
            "HLS session started | id=%s owner=%s mode=%s encoder=%s decode=%s input=%s",
            sid,
            owner,
            mode,
            encoder or "none",
            "hw" if decode_hw else "sw",
            abs_path,
        )
        return session

    async def _watch(self, session: HlsSession) -> None:
        """Surface an encoder that dies mid-session and free its slot at once.

        Without this the playlist simply stops growing: the client stalls on a
        black frame, segment requests 404 and nothing is written to the log.
        """
        try:
            rc = await session.process.wait()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive
            logger.debug("HLS watch failed | id=%s", session.sid, exc_info=True)
            return
        if session.stopping:
            return
        if session.limiter_held:
            session.limiter_held = False
            with contextlib.suppress(Exception):
                await self.limiter.release()
        if rc == 0:
            logger.info("HLS encoder finished | id=%s input=%s", session.sid, session.path)
            return
        session.failed = True
        session.failure_reason = f"Encoder exited (rc={rc})"
        logger.error(
            "HLS encoder exited mid-session | id=%s rc=%s input=%s\n--- stderr ---\n%s",
            session.sid,
            rc,
            session.path,
            session.tail(1500) or "(empty)",
        )

    async def _drain(self, session: HlsSession) -> None:
        assert session.process.stderr is not None
        try:
            while True:
                chunk = await session.process.stderr.read(1 << 16)
                if not chunk:
                    break
                session.stderr.append(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("HLS stderr drain failed", exc_info=True)

    async def _wait_playlist(self, session: HlsSession) -> None:
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            text = ""
            try:
                text = session.playlist.read_text(encoding="utf-8")
            except OSError:
                text = ""
            if text.startswith("#EXTM3U") and "#EXTINF" in text:
                return
            if session.process.returncode is not None:
                # ffmpeg may exit (short file) just as the playlist is renamed;
                # give the rename a moment before declaring failure.
                await asyncio.sleep(0.25)
                try:
                    text = session.playlist.read_text(encoding="utf-8")
                except OSError:
                    text = ""
                if text.startswith("#EXTM3U") and "#EXTINF" in text:
                    return
                await asyncio.sleep(0.05)
                raise HlsStartError(f"ffmpeg exited before the first segment: {session.tail(1200) or 'unknown error'}")
            await asyncio.sleep(0.1)
        raise HlsStartError(f"Timed out preparing the stream: {session.tail(1200) or 'no playlist'}")

    async def get(self, sid: str, owner: str) -> HlsSession | None:
        lock = self._ensure_lock()
        async with lock:
            session = self._sessions.get(sid)
            if not session or session.owner != owner:
                return None
            session.last_access = time.monotonic()
            return session

    async def stop(self, sid: str, owner: str) -> bool:
        lock = self._ensure_lock()
        async with lock:
            session = self._sessions.get(sid)
            if not session or session.owner != owner:
                return False
            self._sessions.pop(sid, None)
        await self._terminate(session, remove=True)
        logger.info("HLS session stopped | id=%s owner=%s", sid, owner)
        return True

    async def stop_all(self) -> None:
        lock = self._ensure_lock()
        async with lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            await self._terminate(session, remove=True)
        if self._sweeper and not self._sweeper.done():
            self._sweeper.cancel()
        self._sweeper = None

    async def _terminate(self, session: HlsSession, *, remove: bool) -> None:
        session.stopping = True
        for task in (session.drain_task, session.watch_task):
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if session.process.returncode is None:
            with contextlib.suppress(Exception):
                session.process.kill()
        with contextlib.suppress(Exception):
            await session.process.wait()
        if session.limiter_held:
            session.limiter_held = False
            with contextlib.suppress(Exception):
                await self.limiter.release()
        if remove:
            await asyncio.to_thread(shutil.rmtree, session.directory, ignore_errors=True)

    def _prune_locked(self) -> None:
        """Drop sessions whose ffmpeg exited and that sat past their TTL.

        Failed sessions (non-zero exit) go after FAILED_TTL so a crashed
        encoder cannot hold the per-user slot for the full idle window.
        """
        if not self._sessions:
            return
        now = time.monotonic()
        for sid, session in list(self._sessions.items()):
            if session.process.returncode is None:
                continue
            ttl = FAILED_TTL if session.failed else self.idle_ttl
            if now - session.last_access > ttl:
                self._sessions.pop(sid, None)
                task_registry.spawn(self._terminate(session, remove=True), name=f"video-hls-stop-{sid}")

    def _ensure_sweeper(self) -> None:
        if self._sweeper and not self._sweeper.done():
            return
        self._sweeper = task_registry.spawn(self._sweep_forever(), name="video-hls-sweeper")

    async def _sweep_forever(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("HLS sweeper pass failed", exc_info=True)

    async def sweep_once(self) -> None:
        now = time.monotonic()
        lock = self._ensure_lock()
        async with lock:
            self._prune_locked()
            expired = [session for session in self._sessions.values() if now - session.last_access > self.idle_ttl]
            for session in expired:
                self._sessions.pop(session.sid, None)
        for session in expired:
            await self._terminate(session, remove=True)
            logger.info("HLS session expired | id=%s owner=%s", session.sid, session.owner)
        await self._sweep_orphans(now)

    async def _sweep_orphans(self, now: float) -> None:
        base = self.base_dir()

        def _prune() -> None:
            try:
                entries = list(base.iterdir())
            except OSError:
                return
            for entry in entries:
                try:
                    if entry.is_dir() and entry.name not in self._sessions:
                        age = now - entry.stat().st_mtime
                        if age > self.dir_ttl:
                            shutil.rmtree(entry, ignore_errors=True)
                except OSError:
                    continue

        await asyncio.to_thread(_prune)


class _NullSuppress:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, Exception)


def contextlib_suppress() -> _NullSuppress:
    return _NullSuppress()


def rewrite_playlist(text: str, token: str | None) -> str:
    """Append ``?token=`` to segment/init URIs when the caller authenticated by query.

    Same-origin cookie auth needs no rewrite; API-key clients (Android) request
    the playlist with ``?token=`` and their segment requests must carry it too.
    """
    if not token:
        return text
    suffix = f"?token={quote(token, safe='')}"
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MAP:"):
            line = _MAP_URI.sub(lambda m: f"{m.group(1)}{m.group(2)}{suffix}{m.group(3)}", line)
        elif stripped and not stripped.startswith("#"):
            line = f"{line}{suffix}"
        out.append(line)
    return "\n".join(out) + "\n"


def segment_path(session: HlsSession, name: str) -> Path | None:
    """Resolve an allowlisted segment/init filename inside the session dir."""
    if not SEGMENT_NAME.match(name or ""):
        return None
    target = session.directory / name
    try:
        if target.resolve().parent != session.directory.resolve():
            return None
    except OSError:
        return None
    return target if target.is_file() else None


MANAGER = HlsManager(LIMITER)


async def start_session(
    *,
    owner: str,
    abs_path: str,
    info: dict,
    mode: str,
    quality: str,
    audio_bitrate: str,
    acodec: str,
    track_idx: int,
    start: float,
    engine,
    ffmpeg_bin: str,
) -> dict:
    """Start a bounded fMP4 HLS session with hardware→software fallback.

    Extracted from ``routers/video_station.py`` (#197): the router keeps the
    request gates (path scope, probe, 4K-HDR refusal) and maps the domain
    errors below to HTTP. Raises :class:`HlsLimitError` / :class:`HlsStartError`;
    returns the session payload without the playlist URL.
    """
    duration = float(info.get("duration") or 0)
    engine_status = await engine.status()
    encoder = engine_status.get("encoder") if mode == "transcode" else None
    decode_hw = False
    if mode == "transcode" and encoder:
        decode_hw, _reason = await engine.can_decode_hw(
            abs_path,
            info,
            encoder,
            engine_status.get("device"),
        )

    def _factory(out_dir: str, use_encoder: str | None = encoder, use_decode_hw: bool = decode_hw) -> list[str]:
        return video_engine.build_hls_cmd(
            ffmpeg_bin,
            abs_path,
            info,
            start,
            use_encoder,
            mode,
            track_idx,
            quality,
            audio_bitrate,
            out_dir,
            decode_hw=use_decode_hw,
            device=engine_status.get("device"),
            loglevel=settings.FFMPEG_LOGLEVEL,
            acodec=acodec,
        )

    try:
        session = await MANAGER.start(owner, abs_path, _factory, mode=mode, encoder=encoder, decode_hw=decode_hw)
    except HlsStartError as exc:
        # A hardware probe can pass globally while a specific file fails (e.g.
        # 10-bit HEVC on h264_vaapi). Retry once with software so the browser
        # gets a stream instead of a dead player.
        msg = str(exc).lower()
        hw_failure = encoder in ("vaapi", "qsv") and any(
            marker in msg
            for marker in (
                "no usable encoding profile",
                "error while opening encoder",
                "function not implemented",
                "hwupload",
                "device creation failed",
            )
        )
        if not hw_failure:
            logger.error(
                "HLS start failed | owner=%s mode=%s encoder=%s decode=%s input=%s: %s",
                owner,
                mode,
                encoder or "none",
                "hw" if decode_hw else "sw",
                abs_path,
                exc,
            )
            raise
        logger.warning(
            "Hardware encode failed | owner=%s encoder=%s input=%s — retrying with libx264: %s",
            owner,
            encoder,
            abs_path,
            exc,
        )
        try:
            session = await MANAGER.start(
                owner,
                abs_path,
                lambda out_dir: _factory(out_dir, "libx264", False),
                mode=mode,
                encoder="libx264",
                decode_hw=False,
            )
        except HlsStartError as retry_exc:
            logger.error(
                "HLS software fallback failed | owner=%s input=%s: %s",
                owner,
                abs_path,
                retry_exc,
            )
            raise
        encoder = "libx264"
        decode_hw = False
    return {
        "session": session.sid,
        "duration": duration,
        "mode": mode,
        "encoder": encoder,
        "decode": "hw" if decode_hw else "sw",
        "acodec": acodec,
        "audio_tracks": info.get("audio_tracks", []),
    }


__all__ = [
    "HlsError",
    "HlsLimitError",
    "HlsManager",
    "HlsSession",
    "HlsStartError",
    "MANAGER",
    "rewrite_playlist",
    "segment_path",
    "start_session",
]
