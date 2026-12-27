"""Subprocess plumbing shared by the backup engine, Docker and rclone helpers.

Argument lists only (never `shell=True`), one cancellable operation at a time.
`OperationHandle` is the single mutable state the API returns, and it also owns
the currently running child so `POST /api/backup/cancel` can stop it.
"""

import asyncio
import logging
import re
import time
from typing import Callable, Optional

logger = logging.getLogger("ethos-nas.services.backup_proc")

# rsync progress updates are separated by \r, log lines by \n.
_LINE_BREAK_RE = re.compile(r"[\r\n]")


class OpCancelled(Exception):
    """Raised when the operator cancels a backup/restore/verify operation."""


class OperationHandle:
    """Progress + cancellation for one queued backup operation."""

    def __init__(self, op_id: str, kind: str, schedule: dict, trigger: str) -> None:
        self.op_id = op_id
        self.kind = kind
        self.schedule_id = schedule.get("id")
        self.schedule_name = schedule.get("name", "")
        self.trigger = trigger
        self.started_at = _now()
        self.status = "queued"
        self.phase = "queued"
        self.detail = ""
        self.percent: Optional[float] = None
        self.bytes_done = 0
        self.bytes_total = 0
        self.files_done = 0
        self.files_total = 0
        self.generation: Optional[str] = None
        self.error = ""
        self.cancel_requested = False
        self.proc: Optional[asyncio.subprocess.Process] = None

    # ── progress ─────────────────────────────────────────────────────────
    def set_phase(self, phase: str, detail: str = "") -> None:
        self.phase = phase
        self.detail = (detail or "")[:300]
        self.status = "running"

    def set_progress(self, percent=None, bytes_done=None, bytes_total=None, files_done=None, files_total=None) -> None:
        if percent is not None:
            self.percent = max(0.0, min(100.0, float(percent)))
        if bytes_done is not None:
            self.bytes_done = max(0, int(bytes_done))
        if bytes_total is not None:
            self.bytes_total = max(0, int(bytes_total))
        if files_done is not None:
            self.files_done = max(0, int(files_done))
        if files_total is not None:
            self.files_total = max(0, int(files_total))

    def snapshot(self) -> dict:
        return {
            "op_id": self.op_id,
            "kind": self.kind,
            "schedule_id": self.schedule_id,
            "schedule_name": self.schedule_name,
            "trigger": self.trigger,
            "status": self.status,
            "phase": self.phase,
            "detail": self.detail,
            "percent": self.percent,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "files_done": self.files_done,
            "files_total": self.files_total,
            "generation": self.generation,
            "error": self.error,
            "started_at": self.started_at,
            "cancel_requested": self.cancel_requested,
        }

    # ── cancellation ─────────────────────────────────────────────────────
    def attach(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        if self.cancel_requested:
            _terminate(proc)

    def detach(self, proc: asyncio.subprocess.Process) -> None:
        if self.proc is proc:
            self.proc = None

    def check(self) -> None:
        if self.cancel_requested:
            raise OpCancelled("Cancelled by the operator")

    def cancel(self) -> None:
        self.cancel_requested = True
        if self.proc is not None:
            _terminate(self.proc)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:  # intentional: process already exited
        return


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    _terminate(proc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:  # intentional: process already exited
            pass


async def run(
    args: list[str], *, op: Optional[OperationHandle] = None, capture: bool = True, stdout_null: bool = False, timeout: Optional[float] = None
) -> tuple[int, bytes, bytes]:
    """Run a child process; returns (returncode, stdout, stderr)."""
    if op is not None:
        op.check()
    logger.debug("backup: exec %s", " ".join(args))
    # Explicit arguments instead of a **kwargs dict: create_subprocess_exec's
    # overloads cannot be matched from a dict, and pyright flags every such call.
    if stdout_null or not capture:
        stdout_target: int = asyncio.subprocess.DEVNULL
    else:
        stdout_target = asyncio.subprocess.PIPE
    stderr_target: int = asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL
    proc = await asyncio.create_subprocess_exec(*args, stdout=stdout_target, stderr=stderr_target)
    if op is not None:
        op.attach(proc)
    try:
        if timeout is not None:
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                await _stop(proc)
                logger.error("backup: timeout after %s s for %s", timeout, " ".join(args))
                return 124, b"", b"timeout"
        else:
            out, err = await proc.communicate()
    except asyncio.CancelledError:
        await _stop(proc)
        raise
    finally:
        if op is not None:
            op.detach(proc)
    return proc.returncode or 0, out or b"", err or b""


async def run_streaming(args: list[str], *, op: OperationHandle, on_line: Callable[[str], None]) -> tuple[int, str]:
    """Run a child and feed every stdout/stderr line to `on_line` as it arrives.

    Used for `rsync --info=progress2`, where the UI needs live percentages.
    Returns (returncode, combined output).
    """
    op.check()
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    op.attach(proc)
    chunks: list[str] = []

    async def pump(stream: Optional[asyncio.StreamReader]) -> None:
        if stream is None:
            return
        buffer = ""
        while True:
            raw = await stream.read(4096)
            if not raw:
                break
            buffer += raw.decode(errors="replace")
            # rsync --info=progress2 terminates updates with \r, not \n.
            parts = _LINE_BREAK_RE.split(buffer)
            buffer = parts.pop()
            for line in parts:
                if not line.strip():
                    continue
                chunks.append(line)
                try:
                    on_line(line)
                except Exception:  # intentional: a parser bug must not kill the backup
                    logger.debug("backup: progress parser failed for %r", line, exc_info=True)
        if buffer.strip():
            chunks.append(buffer)
            try:
                on_line(buffer)
            except Exception:  # intentional: a parser bug must not kill the backup
                logger.debug("backup: progress parser failed for %r", buffer, exc_info=True)

    try:
        await asyncio.gather(pump(proc.stdout), pump(proc.stderr))
        await proc.wait()
    except asyncio.CancelledError:
        await _stop(proc)
        raise
    finally:
        op.detach(proc)
    return proc.returncode or 0, "\n".join(chunks)


async def run_to_file(
    args: list[str], path: str, *, op: Optional[OperationHandle] = None, limit_bytes: int = 0
) -> tuple[int, bytes]:
    """Run a child and stream its stdout into `path` (binary).

    Docker volume archives use this instead of a bind mount so the archive is
    written by the **core process**: an alpine container writing into the
    destination folder leaves a root-owned file that the service user cannot
    hash/rename on a host with ACLs (or a NAS filesystem) — and the destination
    never has to be exposed to a container.

    Returns ``(returncode, stderr_tail)``. Cancellation kills the child and
    raises `OpCancelled`; the caller removes the partial file.
    """
    if op is not None:
        op.check()
    logger.debug("backup: exec (to file) %s", " ".join(args))
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if op is not None:
        op.attach(proc)
    errors: list[bytes] = []

    async def drain() -> None:
        if proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                return
            errors.append(chunk)
            if sum(len(item) for item in errors) > 65536:
                del errors[0]

    drain_task = asyncio.create_task(drain())
    try:
        with open(path, "wb") as handle:
            assert proc.stdout is not None
            while True:
                if op is not None:
                    op.check()
                chunk = await proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                if op is not None:
                    op.bytes_done = handle.tell()
                if limit_bytes and handle.tell() > limit_bytes:
                    raise RuntimeError(f"archive exceeded {limit_bytes} bytes")
        await drain_task
        await proc.wait()
    except BaseException:  # cancellation, OpCancelled, disk error: kill the child
        await _stop(proc)
        raise
    finally:
        if op is not None:
            op.detach(proc)
    return proc.returncode or 0, b"".join(errors)
