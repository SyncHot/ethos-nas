#!/usr/bin/env python3
"""Behavioral test for Podcast app UI (issue #690).

Verifies backend podcast subscription flow and that the frontend app implements
episode list view with download/stream controls — the behavior added in fix/issue-690.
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
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "podcast-test-secret"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _mint_jwt() -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": "admin",
                "role": "admin",
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call_json(base: str, method: str, path: str, token: str | None = None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"{}")
            except ValueError:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 60.0) -> bool:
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
    data_dir = tempfile.mkdtemp(prefix="ethos-podcast-test-")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["ETHOS_DATA_DIR"] = data_dir
    env["ETHOS_JWT_SECRET"] = SECRET
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "backend.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "error",
    ]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not _wait_ready(base, proc):
            print("[FAIL] server did not become ready")
            return 1
        token = _mint_jwt()
        # Create a podcast subscription via API
        sub_body = {"podcast": {"title": "Test Podcast", "rss_url": "http://example.com/feed.xml"}}
        status, resp = _call_json(base, "POST", "/api/music/podcasts/subscribe", token, sub_body)
        print(f"[INFO] subscribe API status {status} resp {resp}")
        if status not in (200, 201):
            print(f"[FAIL] subscribe API returned {status}")
            return 1
        # Verify subscription persisted
        status2, resp2 = _call_json(base, "GET", "/api/music/state", token)
        if status2 != 200:
            print(f"[FAIL] state API returned {status2}")
            return 1
        subs = resp2.get("podcasts", {}).get("subscribed", [])
        if not subs or subs[0].get("title") != "Test Podcast":
            print(f"[FAIL] subscription not found in state")
            return 1
        # Verify frontend app implements episode view
        podcast_js = ROOT / "frontend" / "static" / "apps" / "podcast.js"
        if not podcast_js.exists():
            print("[FAIL] podcast.js missing")
            return 1
        src = podcast_js.read_text(encoding="utf-8")
        checks = {
            "view-episodes button": 'data-act="view-episodes"' in src,
            "download button": 'data-act="download-ep"' in src,
            "stream button": 'data-act="stream-ep"' in src,
            "selectedPodId state": "selectedPodId" in src,
        }
        failed = [k for k, v in checks.items() if not v]
        if failed:
            print(f"[FAIL] frontend missing features: {', '.join(failed)}")
            return 1
        print("[PASS] Podcast subscription API works and frontend implements episode view/download/stream")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        import shutil

        shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
