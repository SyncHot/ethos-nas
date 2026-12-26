"""EthOS NAS — Editor SSH terminal WebSocket proxy (#314).

`/ws/terminal-ssh/{host_id}` gives an authenticated user an interactive PTY on
a *saved* SSH host (the editor remote-host manager, #525) — a shell on the
remote box next to the editor. The target allowlist is the saved-hosts store:
no arbitrary hosts, no arbitrary commands.

Wire contract (docs/api-conventions.md, skill ws-endpoint):
  - JWT mandatory — query `token` or the `ethos_token` cookie, same as
    /ws/terminal; missing/garbage → accept + close **4001**.
  - Unknown, foreign-owned or corrupt host records all close **4002** with one
    identical message (no enumeration oracle); capacity → **1013**; spawn
    failure → **1011**; clean shell exit → **1000**.
  - `ssh -tt` runs as an argument list (never shell=True). Secrets never enter
    argv: key auth uses a 0600 temp key file, password auth sshpass's SSHPASS
    env (services/editor_ssh_service.prepare_terminal_session).
  - Every path cleans up in `finally`: PTY fds, loop readers/writers, the ssh
    child and the temp key file.

AuthZ: any authenticated user may open sessions on their OWN hosts; admins on
every host (`svc.get_host_internal` → `_require_access`). This is a shell on a
remote box, not on the NAS — /ws/terminal stays admin-only and untouched.
"""

import asyncio
import contextlib
import logging
import os
import subprocess
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.routers.terminal import (
    PTY_BUF_HIGH_S,
    PTY_BUF_LOW_S,
    PTY_READ_CHUNK,
    PTY_WRITE_CHUNK,
    _apply_resize,
    _pty_preexec,
    _read_resize,
    _terminate_session,
)
from backend.services import editor_ssh_service as svc

try:
    import fcntl
    import pty
except ImportError:  # non-Unix platform — the endpoint reports 1011 instead
    fcntl = pty = None

logger = logging.getLogger("ethos-nas.routers.editor_ssh_terminal")
router = APIRouter()

MAX_SSH_SESSIONS = 16
MAX_SSH_SESSIONS_PER_USER = 4

_active_sessions = 0
_user_sessions: dict[str, int] = {}

_HOST_UNAVAILABLE = "host not found or not accessible"


def _capacity_error(username: str) -> bool:
    """True when a new session for `username` must be rejected (1013)."""
    return _active_sessions >= MAX_SSH_SESSIONS or _user_sessions.get(username, 0) >= MAX_SSH_SESSIONS_PER_USER


@router.websocket("/ws/terminal-ssh/{host_id}")
async def ws_terminal_ssh(websocket: WebSocket, host_id: str) -> None:
    """Interactive PTY on a saved SSH host over WebSocket.

    Args:
        websocket: The incoming WebSocket connection.
        host_id: Id of a saved host the caller may access (own host, or any
                 host for admins). Everything else closes 4002.
    """
    token = websocket.query_params.get("token", "")
    if not token:
        # Cookie fallback — same named session cookie as /ws/terminal, so a
        # browser session works without the JWT landing in access logs.
        token = (websocket.cookies.get("ethos_token") or "").strip()
    from backend.routers.auth import _verify_token

    global _active_sessions  # noqa: PLW0603 — module-level session registry, same pattern as terminal.py

    payload = _verify_token(token)
    if not payload:
        await websocket.accept()
        logger.warning("Editor SSH terminal rejected: missing or invalid token")
        await websocket.close(code=4001, reason="Authentication required")
        return
    username = str(payload.get("username", "?"))
    is_admin = str(payload.get("role") or "user") == "admin"

    if _capacity_error(username):
        logger.warning(
            "Editor SSH terminal rejected for %s: session cap reached (active=%d user=%d)",
            username,
            _active_sessions,
            _user_sessions.get(username, 0),
        )
        await websocket.accept()
        await websocket.close(code=1013, reason="Too many editor SSH terminal sessions")
        return

    # Target allowlist = saved hosts only. Unknown / foreign-owned / corrupt
    # records share one message so the endpoint is not an enumeration oracle.
    try:
        rec = svc.get_host_internal(username, is_admin, host_id)
    except (KeyError, PermissionError):
        logger.warning("Editor SSH terminal target %r denied for user %s (not found or not owned)", host_id, username)
        await websocket.accept()
        await websocket.send_text(f"[Error: {_HOST_UNAVAILABLE}]")
        await websocket.close(code=4002, reason=_HOST_UNAVAILABLE)
        return
    except svc.SshError as exc:
        logger.warning("Editor SSH terminal host %r unusable for user %s: %s", host_id, username, exc)
        await websocket.accept()
        await websocket.send_text(f"[Error: {exc}]")
        await websocket.close(code=4002, reason="host credentials unreadable")
        return

    await websocket.accept()
    _active_sessions += 1
    _user_sessions[username] = _user_sessions.get(username, 0) + 1

    loop = asyncio.get_running_loop()
    proc: subprocess.Popen | None = None
    master_fd: int | None = None
    reader_installed = False
    writer_active = [False]
    pump_task: asyncio.Task | None = None
    finalize_task: asyncio.Task | None = None
    auth_cleanup: Any = None

    try:
        if pty is None:
            logger.error("Editor SSH terminal requested but PTY support is unavailable on this platform")
            await websocket.send_text("[Error: PTY not supported on this platform]")
            await websocket.close(code=1011)
            return

        try:
            argv, env, auth_cleanup = svc.prepare_terminal_session(rec)
        except svc.SshError as exc:
            # e.g. password auth without sshpass installed — readable, no 500.
            logger.warning("Editor SSH terminal cannot start for %s: %s", host_id, exc)
            await websocket.send_text(f"[Error: {exc}]")
            await websocket.close(code=1011, reason="terminal unavailable")
            return

        master_fd, slave_fd = pty.openpty()
        fd = master_fd
        # Non-blocking master: a large paste must never block the event loop.
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)
        with contextlib.suppress(OSError):
            _apply_resize(fd, 80, 24)

        try:
            child = subprocess.Popen(  # nosec B603 — fixed argv list, no shell
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
                preexec_fn=_pty_preexec,
                env=env,
            )
        except Exception as exc:
            logger.error("Failed to start editor SSH terminal (host=%s user=%s): %s", host_id, username, exc)
            os.close(fd)
            master_fd = None
            await websocket.send_text(f"[Error: could not start ssh: {exc}]")
            await websocket.close(code=1011)
            return
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        proc = child

        logger.info(
            "Editor SSH terminal started: host_id=%s user=%s remote=%s@%s pid=%d",
            host_id,
            username,
            rec.get("_user"),
            rec.get("_hostname"),
            child.pid,
        )

        # ── PTY output pump (same backpressure contract as /ws/terminal) ──
        out_buf = bytearray()
        eof = loop.create_future()
        reader_paused = [False]

        def _pause_reader() -> None:
            if not reader_paused[0]:
                reader_paused[0] = True
                with contextlib.suppress(Exception):
                    loop.remove_reader(fd)

        def _resume_reader() -> None:
            if reader_paused[0]:
                reader_paused[0] = False
                loop.add_reader(fd, _on_readable)

        async def _drain() -> None:
            while out_buf:
                take = bytes(out_buf[:PTY_READ_CHUNK])
                del out_buf[: len(take)]
                try:
                    await websocket.send_bytes(take)
                except Exception:
                    # Client gone — stop reading so out_buf cannot grow.
                    _pause_reader()
                    return
                if reader_paused[0] and len(out_buf) <= PTY_BUF_LOW_S:
                    _resume_reader()

        def _on_readable() -> None:
            nonlocal pump_task
            try:
                chunk = os.read(fd, PTY_READ_CHUNK)
            except BlockingIOError:
                return  # non-blocking fd, nothing readable right now
            except OSError:
                chunk = b""
            if chunk:
                out_buf.extend(chunk)
                if len(out_buf) > PTY_BUF_HIGH_S and not reader_paused[0]:
                    _pause_reader()
                if pump_task is None or pump_task.done():
                    pump_task = loop.create_task(_drain())
            elif not eof.done():
                eof.set_result(None)

        async def _finalize() -> None:
            """Wait for PTY EOF, reap the process and tell the client."""
            await eof
            code = -1
            child = proc
            if child is not None:

                def _reap() -> int | None:
                    try:
                        return child.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        return None

                code = await loop.run_in_executor(None, _reap)
                if code is None:
                    code = child.returncode if child.returncode is not None else -1
            logger.info("Editor SSH terminal exited: host_id=%s user=%s code=%s", host_id, username, code)
            try:
                await websocket.send_text(f"\r\n\x1b[90m[ssh session ended with code {code}]\x1b[0m\r\n")
                await websocket.close(code=1000, reason="shell exited")
            except Exception as exc:
                logger.debug("Could not send ssh-exit notice for %s (client likely gone): %s", host_id, exc)

        # ── Input buffer: WebSocket → PTY master, chunked with backpressure ──
        in_buf = bytearray()

        def _pump_input() -> None:
            while in_buf:
                take = bytes(in_buf[:PTY_WRITE_CHUNK])
                try:
                    written = os.write(fd, take)
                except BlockingIOError:
                    if not writer_active[0]:
                        loop.add_writer(fd, _pump_input)
                        writer_active[0] = True
                    return
                except OSError as exc:
                    logger.warning("PTY write failed for editor SSH host %s: %s", host_id, exc)
                    in_buf.clear()
                    return
                del in_buf[:written]
            if writer_active[0]:
                with contextlib.suppress(Exception):
                    loop.remove_writer(fd)
                writer_active[0] = False

        def _enqueue_input(data: bytes) -> None:
            if len(in_buf) + len(data) > PTY_BUF_HIGH_S:
                logger.warning("Editor SSH input buffer overflow for %s — dropping input", host_id)
                return
            in_buf.extend(data)
            _pump_input()

        loop.add_reader(fd, _on_readable)
        reader_installed = True
        finalize_task = loop.create_task(_finalize())

        # ── Receive loop: binary → PTY, resize control frames, disconnect ──
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if "bytes" in msg:
                _enqueue_input(msg["bytes"])
            elif "text" in msg:
                size, is_control = _read_resize(msg["text"])
                if is_control:
                    if size is not None:
                        try:
                            _apply_resize(fd, *size)
                        except OSError as exc:
                            logger.warning("Resize failed for editor SSH host %s: %s", host_id, exc)
                    continue
                # Plain text is literal input (same contract as /ws/terminal —
                # never treat it as control JSON).
                _enqueue_input(msg["text"].encode())
    except WebSocketDisconnect:
        logger.info("Editor SSH terminal disconnected: host_id=%s user=%s", host_id, username)
    except Exception:
        logger.error("Editor SSH terminal failed for host_id=%s user=%s", host_id, username, exc_info=True)
        with contextlib.suppress(Exception):
            await websocket.close(code=1011)
    finally:
        for task in (finalize_task, pump_task):
            if task is not None and not task.done():
                task.cancel()
        if master_fd is not None and writer_active[0]:
            with contextlib.suppress(Exception):
                loop.remove_writer(master_fd)
        if master_fd is None:
            pass
        elif reader_installed:
            with contextlib.suppress(Exception):
                loop.remove_reader(master_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)
        if proc is not None:
            _terminate_session(proc)
        if auth_cleanup is not None:
            # Temp key file (key auth) — removed only after the child is gone.
            try:
                auth_cleanup()
            except Exception as exc:  # noqa: BLE001 — cleanup must never raise
                logger.debug("Editor SSH terminal cleanup failed for %s: %s", host_id, exc)
        _active_sessions -= 1
        remaining = _user_sessions.get(username, 0) - 1
        if remaining > 0:
            _user_sessions[username] = remaining
        else:
            _user_sessions.pop(username, None)
