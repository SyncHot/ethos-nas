#!/usr/bin/env python3
"""Regression test for WebSocket session revocation (issue #1158).

Starts an isolated instance, mints tokens directly (no PAM dependency), seeds
a revoked session record, and verifies the WS handlers reject the revoked
token while an active token is accepted.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "ws-auth-revocation-test-secret"
_results = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str, jti: str, username: str = "ws-test") -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": username,
                "role": role,
                "e": 0,
                "jti": jti,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/system/status", timeout=2) as resp:
                if resp.status == 401:
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def main() -> int:
    if os.environ.get("ETHOS_TEST_BASE"):
        print("[SKIP] test_ws_auth_revocation starts its own instance; run it without ETHOS_TEST_BASE")
        return 77

    try:
        import websockets  # type: ignore[import-not-found]
    except ImportError:
        print("[SKIP] websockets not installed")
        return 77

    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="ethos-ws-auth-"))
    base = f"http://127.0.0.1:{port}"
    ws_base = base.replace("http://", "ws://")
    revoked_jti = "revoked-session-1158"
    active_jti = "active-session-1158"
    now = "2027-01-02T00:00:00Z"
    sessions = {
        "version": 1,
        "sessions": {
            revoked_jti: {
                "id": revoked_jti,
                "user": "ws-test",
                "user_id": "1",
                "device": "test",
                "ip": "127.0.0.1",
                "created_at": now,
                "last_seen": now,
                "revoked_at": now,
            },
            active_jti: {
                "id": active_jti,
                "user": "ws-test",
                "user_id": "1",
                "device": "test",
                "ip": "127.0.0.1",
                "created_at": now,
                "last_seen": now,
                "revoked_at": None,
            },
        },
    }
    (tmp / "sessions.json").write_text(json.dumps(sessions), encoding="utf-8")

    env = {
        **os.environ,
        "ETHOS_DATA_DIR": str(tmp),
        "ETHOS_JWT_SECRET": SECRET,
        "ETHOS_PORT": str(port),
        "ETHOS_DEBUG": "0",
    }
    log_path = tmp / "server.log"
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        print(f"[live] isolated instance on {base}")
        if not _wait_ready(base, proc):
            print(log_path.read_text()[-2000:])
            check("isolated instance became ready", False)
            return 1

        admin_active = _token("admin", active_jti)
        admin_revoked = _token("admin", revoked_jti)

        async def run_checks():
            try:
                async with websockets.connect(
                    f"{ws_base}/ws/logs?token={admin_revoked}", open_timeout=5
                ) as sock:
                    await asyncio.wait_for(sock.recv(), 2)
                check("revoked token rejected on /ws/logs", False, "connection stayed open")
            except Exception as exc:
                check("revoked token rejected on /ws/logs", True, str(exc)[:120])

            try:
                async with websockets.connect(
                    f"{ws_base}/ws/notifications?token={admin_active}", open_timeout=5
                ) as sock:
                    frame = json.loads(await asyncio.wait_for(sock.recv(), 5))
                    check("active token accepted on /ws/notifications", frame.get("type") == "sync", str(frame)[:120])
            except Exception as exc:
                check("active token accepted on /ws/notifications", False, str(exc)[:120])

        asyncio.run(run_checks())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
