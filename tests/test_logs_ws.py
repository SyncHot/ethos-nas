#!/usr/bin/env python3
"""Unified Logs WebSocket — one socket, JSON frames, admin-only (live instance).

Covers docs/logs.md:
  • 4001/4003 handshake rejection (no token / non-admin)
  • `source=app` pushes an `entry` frame after an ingest
  • file sources validate the `/var/log` allowlist and report errors as frames
  • unknown sources and invalid container names fail with a JSON `error` frame
  • container streams run off the default executor and stop on disconnect
  • the legacy `/ws/logs/system` path uses the same handler
  • the legacy `/ws/logs/<container>` path streams frames like `?source=container:`
    (happy path, #115 TG1 — previously only the error frame was tested)
  • cancelling a streaming task mid-`tail -f` ends quietly and reaps the
    subprocess — no `Exception in ASGI application` on graceful shutdown (#395)

    .venv/bin/python tests/test_logs_ws.py
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "logs-ws-test-secret"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str, username: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base: str, method: str, path: str, token: str | None = None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except OSError:
        return 0, None


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _call(base, "GET", "/api/system/status")[0] == 401:
            return True
        time.sleep(0.3)
    return False


def _ws_checks(base: str, admin: str, user: str) -> None:
    try:
        import websockets
    except ImportError:
        print("  [SKIP] websockets not installed")
        return

    ws_base = base.replace("http://", "ws://")

    async def connect_rejected(url: str) -> bool:
        try:
            async with websockets.connect(url, open_timeout=5):
                return False
        except Exception:
            return True

    async def first_frames(url: str, count: int = 1) -> list[dict]:
        frames = []
        async with websockets.connect(url, open_timeout=5) as socket:
            for _ in range(count):
                frames.append(json.loads(await asyncio.wait_for(socket.recv(), 5)))
        return frames

    async def scenario() -> None:
        check("no token → handshake rejected", await connect_rejected(f"{ws_base}/ws/logs?source=app"))
        check("non-admin → handshake rejected", await connect_rejected(f"{ws_base}/ws/logs?source=app&token={user}"))
        check(
            "non-admin file source rejected",
            await connect_rejected(f"{ws_base}/ws/logs?source=file:/var/log/syslog&token={user}"),
        )

        # Live app stream: ingest must produce a JSON `entry` frame.
        async with websockets.connect(
            f"{ws_base}/ws/logs?source=app&token={admin}",
            open_timeout=5,
        ) as socket:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                lambda: _call(
                    base,
                    "POST",
                    "/api/logs/ingest",
                    user,
                    {"level": "warning", "message": "ws live probe", "source": "browser:logs"},
                ),
            )
            matched = None
            # The socket also carries uvicorn access/error INFO rows — read until
            # our probe shows up (or the timeout proves the push is broken).
            for _ in range(12):
                frame = json.loads(await asyncio.wait_for(socket.recv(), 5))
                if frame.get("type") == "entry" and (frame.get("entry") or {}).get("message") == "ws live probe":
                    matched = frame
                    break
            check("app stream pushes an entry frame", matched is not None, str(matched)[:160])
            check(
                "entry carries the browser app",
                (matched or {}).get("entry", {}).get("app") == "browser",
                str(matched)[:160],
            )

        frames = await first_frames(f"{ws_base}/ws/logs?source=file:/var/log/ethos-does-not-exist.log&token={admin}", 1)
        check("missing file reports an error frame", frames[0].get("type") == "error", str(frames)[:160])

        frames = await first_frames(f"{ws_base}/ws/logs?source=file:/etc/passwd&token={admin}", 1)
        check(
            "file outside the allowlist reports an error frame",
            frames[0].get("type") == "error" and "outside" in str(frames[0].get("detail", "")).lower(),
            str(frames)[:160],
        )

        frames = await first_frames(f"{ws_base}/ws/logs?source=container:-bad&token={admin}", 1)
        check("invalid container name reports an error frame", frames[0].get("type") == "error", str(frames)[:160])

        container_url = f"{ws_base}/ws/logs?source=container:test-fake&tail=5&token={admin}"
        async with websockets.connect(container_url, open_timeout=5) as socket:
            frame = json.loads(await asyncio.wait_for(socket.recv(), 5))
        check(
            "container log stream emits docker logs lines",
            frame.get("type") == "line"
            and frame.get("source") == "container:test-fake"
            and "hello test-fake" in str(frame.get("line", "")),
            str(frame)[:160],
        )
        pidfile = Path(os.environ["FAKE_DOCKER_PIDFILE"])
        child_pid = 0
        for _ in range(60):
            try:
                child_pid = int(pidfile.read_text().strip())
                break
            except (OSError, ValueError):
                await asyncio.sleep(0.05)
        alive = bool(child_pid) and Path(f"/proc/{child_pid}").exists()
        for _ in range(60):
            if not child_pid or not Path(f"/proc/{child_pid}").exists():
                alive = False
                break
            await asyncio.sleep(0.05)
        check("closing container WS stops docker logs", bool(child_pid) and not alive, f"pid={child_pid}")

        for _ in range(10):
            async with websockets.connect(container_url, open_timeout=5) as socket:
                await asyncio.wait_for(socket.recv(), 5)
        started = time.time()
        status, _events = _call(base, "GET", "/api/logs/files", admin)
        elapsed = time.time() - started
        check(
            "default executor stays responsive after container streams",
            status == 200 and elapsed < 5,
            f"status={status} elapsed={elapsed:.2f}s",
        )

        frames = await first_frames(f"{ws_base}/ws/logs?source=nope&token={admin}", 1)
        check("unknown source reports an error frame", frames[0].get("type") == "error", str(frames)[:160])

        frames = await first_frames(f"{ws_base}/ws/logs/system?path=/var/log/ethos-does-not-exist.log&token={admin}", 1)
        check("legacy /ws/logs/system uses the same JSON contract", frames[0].get("type") == "error", str(frames)[:160])

        # Legacy path form /ws/logs/{container_name} — happy path (#115 TG1).
        # Runs last: it reuses the fake-docker harness, and the pidfile checks
        # above must not observe this connection's docker-logs child.
        frames = await first_frames(f"{ws_base}/ws/logs/test-fake?token={admin}", 1)
        check(
            "legacy /ws/logs/<container> streams docker logs lines",
            frames[0].get("type") == "line"
            and frames[0].get("source") == "container:test-fake"
            and "hello test-fake" in str(frames[0].get("line", "")),
            str(frames)[:160],
        )

    asyncio.run(scenario())


def _cancellation_checks() -> None:
    """#395 — task cancellation (graceful shutdown) must end quietly.

    Drives `logs_ws._stream_file` directly with a stub WebSocket: cancel the
    handler task after the first line and assert the task completes without
    raising (no CancelledError leak into ASGI), the socket is closed, and the
    `tail` subprocess is reaped. Other stream errors keep their error frame —
    covered by the live checks above (`missing file`, `outside allowlist`).
    """
    import sys as _sys

    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from backend.routers import logs_ws

    class _StubWebSocket:
        def __init__(self) -> None:
            self.frames: list[dict] = []
            self.closed = False

        async def accept(self) -> None:
            pass

        async def send_text(self, data: str) -> None:
            self.frames.append(json.loads(data))

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = True

    async def scenario() -> None:
        real_spawn = asyncio.create_subprocess_exec
        spawned: list = []

        async def recording_spawn(*args, **kwargs):
            proc = await real_spawn(*args, **kwargs)
            spawned.append(proc)
            return proc

        logs_ws.asyncio.create_subprocess_exec = recording_spawn  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory(prefix="ethos-logs-cancel-") as tmp:
                path = os.path.join(tmp, "stream.log")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("line one\n" * 5)
                ws = _StubWebSocket()
                # The stub implements the WebSocket surface _stream_file uses;
                # it is not a real fastapi WebSocket instance.
                task = asyncio.create_task(logs_ws._stream_file(ws, path))  # type: ignore[arg-type]
                for _ in range(100):
                    if any(frame.get("type") == "line" for frame in ws.frames):
                        break
                    await asyncio.sleep(0.05)
                got_line = any(frame.get("type") == "line" for frame in ws.frames)

                task.cancel()
                try:
                    await asyncio.wait_for(task, 5)
                    finished_quietly = True
                except asyncio.CancelledError:
                    finished_quietly = False
                except Exception:  # noqa: BLE001 — any other leak fails the check
                    finished_quietly = False

                reaped = bool(spawned) and spawned[0].returncode is not None
                error_frames = [f for f in ws.frames if f.get("type") == "error"]
                check(
                    "file stream cancellation ends quietly and reaps tail (#395)",
                    got_line and finished_quietly and reaped and ws.closed and not error_frames,
                    f"line={got_line} quiet={finished_quietly} reaped={reaped} closed={ws.closed}",
                )
        finally:
            logs_ws.asyncio.create_subprocess_exec = real_spawn  # type: ignore[assignment]

    asyncio.run(scenario())


def main() -> int:
    _cancellation_checks()
    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="ethos-logs-ws-"))
    base = f"http://127.0.0.1:{port}"
    log_path = tmp / "server.log"
    fake_bin = tmp / "bin"
    fake_bin.mkdir()
    pidfile = tmp / "fake-docker.pid"
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "inspect" ]; then echo fake-docker-id; exit 0; fi\n'
        'if [ "$1" = "logs" ]; then\n'
        "  for last; do :; done\n"
        '  echo "hello $last"\n'
        '  echo $$ > "$FAKE_DOCKER_PIDFILE"\n'
        "  exec sleep 60\n"
        "fi\n"
        "exit 1\n"
    )
    fake_docker.chmod(0o755)
    os.environ["FAKE_DOCKER_PIDFILE"] = str(pidfile)
    env = {
        **os.environ,
        "ETHOS_DATA_DIR": str(tmp),
        "ETHOS_JWT_SECRET": SECRET,
        "ETHOS_PORT": str(port),
        "ETHOS_DEBUG": "0",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "FAKE_DOCKER_PIDFILE": str(pidfile),
    }
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        print(f"\n[live] isolated instance on {base}")
        if not _wait_ready(base, proc):
            print(log_path.read_text()[-2500:])
            check("isolated instance became ready", False)
            return 1
        _ws_checks(base, _token("admin", "ws-admin"), _token("user", "ws-guest"))

        failed = [item for item in _results if not item[1]]
        print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
        if failed:
            for name, _ok, detail in failed:
                print(f"  FAILED: {name} — {detail}")
            return 1
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
