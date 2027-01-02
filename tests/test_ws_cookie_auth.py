#!/usr/bin/env python3
"""Regression test for WS cookie auth — issue #1155.

Verifies that /ws/notifications and /ws/surveillance accept the session
cookie named AUTH_COOKIE ("ethos_token") and do NOT accept a cookie named
"token".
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "ws-cookie-test-secret"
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


def _token(role: str, username: str = "ws-test") -> str:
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


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    import urllib.request, urllib.error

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
        print(
            "[SKIP] test_ws_cookie_auth starts its own instance; run it without ETHOS_TEST_BASE (see docs/vm-testing.md)"
        )
        return 77
    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="ethos-ws-cookie-"))
    base = f"http://127.0.0.1:{port}"
    ws_base = base.replace("http://", "ws://")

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

        admin = _token("admin")

        # Test notifications WS cookie auth
        try:
            import websockets
        except ImportError:
            print("  [SKIP] websockets not installed")
            return 77

        async def run_checks():
            # Accept with ethos_token cookie
            try:
                async with websockets.connect(
                    f"{ws_base}/ws/notifications",
                    additional_headers=[("Cookie", f"ethos_token={admin}")],
                    open_timeout=5,
                ) as sock:
                    frame = json.loads(await asyncio.wait_for(sock.recv(), 5))
                    ok = frame.get("type") == "sync"
                    check("notifications WS accepts ethos_token cookie", ok, str(frame)[:120])
            except Exception as exc:
                check("notifications WS accepts ethos_token cookie", False, str(exc))

            # Reject with token cookie
            rejected = False
            try:
                async with websockets.connect(
                    f"{ws_base}/ws/notifications",
                    additional_headers=[("Cookie", f"token={admin}")],
                    open_timeout=5,
                ) as sock:
                    # If connection succeeds, try to read; should close quickly
                    await asyncio.wait_for(sock.recv(), 2)
            except Exception:
                rejected = True
            check("notifications WS rejects token cookie", rejected)

            # Surveillance WS accepts ethos_token cookie
            try:
                async with websockets.connect(
                    f"{ws_base}/ws/surveillance",
                    additional_headers=[("Cookie", f"ethos_token={admin}")],
                    open_timeout=5,
                ) as sock:
                    # First frame is status
                    frame = json.loads(await asyncio.wait_for(sock.recv(), 5))
                    ok = frame.get("type") == "status"
                    check("surveillance WS accepts ethos_token cookie", ok, str(frame)[:120])
            except Exception as exc:
                check("surveillance WS accepts ethos_token cookie", False, str(exc))

            # Surveillance WS rejects token cookie
            rejected = False
            try:
                async with websockets.connect(
                    f"{ws_base}/ws/surveillance",
                    additional_headers=[("Cookie", f"token={admin}")],
                    open_timeout=5,
                ) as sock:
                    await asyncio.wait_for(sock.recv(), 2)
            except Exception:
                rejected = True
            check("surveillance WS rejects token cookie", rejected)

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
