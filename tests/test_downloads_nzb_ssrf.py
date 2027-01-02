#!/usr/bin/env python3
"""SSRF regression test for POST /api/downloads/nzb-queue.

Verifies that the NZB queue endpoint validates URLs and rejects private/
loopback addresses before attempting a fetch, and that non-http(s) schemes
are rejected with 400.
"""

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
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "downloads-test-secret"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": f"dl-{role}",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base, method, path, token=None, params=None):
    query = urllib.parse.urlencode(params) if params else ""
    url = base + path + (f"?{query}" if query else "")
    req = urllib.request.Request(url, data=None, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        return exc.code, parsed


def _wait_ready(base, proc, timeout=25.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            status, _ = _call(base, "GET", "/api/system/status")
        except OSError:
            status = 0
        if status == 401:
            return True
        time.sleep(0.3)
    return False


def main():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ethos-dl-nzb-test-"))
    env = {
        **os.environ,
        "ETHOS_PORT": str(port),
        "ETHOS_DATA_DIR": str(data_dir),
        "ETHOS_JWT_SECRET": SECRET,
    }
    log_path = data_dir / "server.log"
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        if not _wait_ready(base, proc):
            print("Server failed to start")
            print(log_path.read_text()[-2000:])
            return 1
        user = _token("user")
        # 1. Private loopback IP must be rejected with 403 before fetch
        status, body = _call(
            base,
            "POST",
            "/api/downloads/nzb/queue",
            user,
            {"nzb_url": "http://127.0.0.1:9000/api/system/status", "category": "", "folder": ""},
        )
        if status != 403:
            print(f"FAIL: private IP not rejected (got {status}, body={body})")
            return 1
        print("PASS: private loopback IP rejected with 403")

        # 2. Private RFC1918 IP must be rejected
        status, body = _call(
            base,
            "POST",
            "/api/downloads/nzb/queue",
            user,
            {"nzb_url": "http://192.168.0.1/nzb", "category": "", "folder": ""},
        )
        if status != 403:
            print(f"FAIL: private RFC1918 IP not rejected (got {status}, body={body})")
            return 1
        print("PASS: private RFC1918 IP rejected with 403")

        # 3. file:// scheme must be rejected with 400
        status, body = _call(
            base,
            "POST",
            "/api/downloads/nzb/queue",
            user,
            {"nzb_url": "file:///etc/passwd", "category": "", "folder": ""},
        )
        if status != 400:
            print(f"FAIL: file:// not rejected (got {status}, body={body})")
            return 1
        print("PASS: file:// scheme rejected with 400")

        # 4. Non-http scheme rejected
        status, body = _call(
            base,
            "POST",
            "/api/downloads/nzb/queue",
            user,
            {"nzb_url": "ftp://example.com/nzb", "category": "", "folder": ""},
        )
        if status not in (400, 403):
            print(f"FAIL: ftp scheme not rejected (got {status}, body={body})")
            return 1
        print(f"PASS: non-http scheme rejected with {status}")

        print("All SSRF checks passed")
        return 0
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
