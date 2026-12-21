#!/usr/bin/env python3
"""Cameras WebSocket — /ws/surveillance auth contract (#115 TG1).

Covers the gap found by the Phase 7 coverage audit (§8): the socket had no
tests at all. Runs against an isolated live instance (the pattern of
tests/test_logs_ws.py) and verifies:

  • static contract — the auth-failure path closes with 4001, the
    ws-endpoint skill's code for missing/invalid token (clients stop
    reconnecting permanently on it). The endpoint closes *before* accept,
    which uvicorn surfaces as an HTTP 403 handshake rejection.
  • no token → connect rejected; invalid token → connect rejected.
  • valid admin token → connect works and the first frame is the JSON
    status frame ({"type":"status","cameras":[…]}).
  • valid plain-user token → connect works too (camera list filtered by
    the caller's viewers grants — empty here, but the socket must not drop).

Self-cleaning: throwaway DATA_DIR + server process removed at the end.

Run:  .venv/bin/python tests/test_surveillance_ws.py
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
SECRET = "surveillance-ws-test-secret"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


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


def _call(base: str, path: str) -> int:
    request = urllib.request.Request(base + path)  # nosec: B310 — BASE is loopback
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # nosec: B310
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return 0


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _call(base, "/api/system/status") == 401:
            return True
        time.sleep(0.3)
    return False


def test_static_contract() -> int:
    """The auth-failure path uses the ws-endpoint skill's 4001 code."""
    print("\n[static — close-code contract]")
    failures = 0
    source = (ROOT / "backend" / "routers" / "surveillance_ws.py").read_text()
    if not check(
        "surveillance_ws closes with 4001 on missing/invalid token",
        "close(code=4001" in source,
        "no close(code=4001 …) in backend/routers/surveillance_ws.py",
    ):
        failures += 1
    return failures


async def _ws_checks(ws_base: str, admin: str, user: str) -> None:
    try:
        import websockets
        from websockets.exceptions import ConnectionClosed
    except ImportError:
        print("  [SKIP] websockets not installed")
        return

    async def rejected(url: str) -> tuple[bool, str]:
        """True when the connect is refused (handshake rejection or a close)."""
        try:
            async with websockets.connect(url, open_timeout=5) as sock:
                # Handshake completed — the app must still close promptly.
                try:
                    while True:
                        await asyncio.wait_for(sock.recv(), 5)
                except ConnectionClosed as exc:
                    code = exc.rcvd.code if exc.rcvd else None
                    return code == 4001, f"connected then closed with {code}"
                return False, "connection stayed open"
        except Exception as exc:  # noqa: BLE001 — any refusal counts; detail says why
            return True, f"{type(exc).__name__}: {exc}"

    async def first_frame(url: str) -> dict | None:
        async with websockets.connect(url, open_timeout=5) as sock:
            return json.loads(await asyncio.wait_for(sock.recv(), 8))

    ok, detail = await rejected(f"{ws_base}/ws/surveillance")
    check("no token → connect rejected", ok, detail)

    ok, detail = await rejected(f"{ws_base}/ws/surveillance?token=***")
    check("invalid token → connect rejected", ok, detail)

    frame = await first_frame(f"{ws_base}/ws/surveillance?token={admin}")
    check(
        "admin token → first frame is the status frame",
        bool(frame) and frame.get("type") == "status" and isinstance(frame.get("cameras"), list),
        str(frame)[:160],
    )

    frame = await first_frame(f"{ws_base}/ws/surveillance?token={user}")
    check(
        "plain-user token → connect works (viewers-filtered, empty list)",
        bool(frame) and frame.get("type") == "status" and frame.get("cameras") == [],
        str(frame)[:160],
    )


def main() -> int:
    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="ethos-surveillance-ws-"))
    base = f"http://127.0.0.1:{port}"
    log_path = tmp / "server.log"
    env = {
        **os.environ,
        "ETHOS_DATA_DIR": str(tmp),
        "ETHOS_JWT_SECRET": SECRET,
        "ETHOS_PORT": str(port),
        "ETHOS_DEBUG": "0",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
    log = open(log_path, "w")  # noqa: SIM115 — closed in finally
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    failures = 0
    try:
        failures += test_static_contract()
        print(f"\n[live] isolated instance on {base}")
        if not _wait_ready(base, proc):
            print(log_path.read_text()[-2500:])
            check("isolated instance became ready", False)
            return 1
        asyncio.run(
            _ws_checks(base.replace("http://", "ws://"), _token("admin", "cam-admin"), _token("user", "cam-guest"))
        )

        failed = [item for item in RESULTS if not item[1]]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} — {detail}")
        failures += len(failed)
        return 1 if failures else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
