#!/usr/bin/env python3
"""A streaming package must reach the browser frame by frame.

`/api/packages/<id>/proxy/...` used to `read()` the whole upstream response, so
an SSE answer (editor assistant, log tail) stayed invisible until it was done.
A request that asks for `text/event-stream` is now relayed unbuffered; every
other request keeps the buffered JSON contract.

The fake package service below writes three frames with a 400 ms gap, so the
timing tells them apart: buffered => all frames at ~1.2 s, streamed => first
frame well before that.

No login and no Docker: the package record is seeded and the fake service runs
in-process on a free loopback port.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-pkg-stream-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA / "data"),
        "ETHOS_JWT_SECRET": "pkg-stream-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402
from backend.routers.packages import _stream_package  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402
from backend.services import packages_store  # noqa: E402

PKG_ID = "streaming-demo"
FRAMES = 3
GAP = 0.4


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeStreamer(BaseHTTPRequestHandler):
    """POST /api/chat => three SSE frames with a pause between them."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):  # keep the test output clean
        return

    def do_GET(self):  # noqa: N802 - stdlib naming
        payload = json.dumps({"ok": True, "kind": "buffered"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):  # noqa: N802 - stdlib naming
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        for index in range(FRAMES):
            frame = f"data: {json.dumps({'index': index})}\n\n".encode()
            self.wfile.write(frame)
            self.wfile.flush()
            if index < FRAMES - 1:
                time.sleep(GAP)
        self.close_connection = True


def main() -> int:
    results: list[bool] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append(bool(ok))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

    fake_port = free_port()
    fake = ThreadingHTTPServer(("127.0.0.1", fake_port), FakeStreamer)
    threading.Thread(target=fake.serve_forever, daemon=True).start()

    pkg_dir = DATA / "data" / "packages" / "apps" / PKG_ID / "frontend"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "app.js").write_text("export function render() {}\n", encoding="utf-8")
    packages_store.add_package(
        {
            "id": PKG_ID,
            "name": "Streaming Demo",
            "version": "1.0.0",
            "icon": "🌊",
            "description": "proxy streaming contract",
            "trust": "pinned",
            "ui": {"mode": "native", "entry": "frontend/app.js", "port": fake_port},
            "files": [{"path": "frontend/app.js", "url": "local", "sha256": "0" * 64, "mode": 420}],
        }
    )

    app_port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(app_port),
        ],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{app_port}"
    token = _create_token("stream-test", "stream-test", "admin")
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                urllib.request.urlopen(base + "/api/system/status", timeout=2)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    break
            except OSError:
                time.sleep(0.3)
        if proc.poll() is not None:
            if proc.stderr is not None:
                print(proc.stderr.read()[-2000:], file=sys.stderr)
            return 1

        # 1) SSE is relayed frame by frame.
        req = urllib.request.Request(
            f"{base}/api/packages/{PKG_ID}/proxy/api/chat",
            data=json.dumps({"prompt": "hi"}).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        started = time.time()
        stamps: list[float] = []
        media_type = ""
        with urllib.request.urlopen(req, timeout=30) as resp:
            media_type = resp.headers.get("Content-Type", "")
            for line in resp:
                if line.strip():
                    stamps.append(time.time() - started)
        total = time.time() - started
        check("content-type stays text/event-stream", "text/event-stream" in media_type, media_type)
        check("all frames arrive", len(stamps) == FRAMES, f"{len(stamps)} of {FRAMES}")
        first = stamps[0] if stamps else total
        check("first frame is not held back until the end", first < GAP * 2, f"first frame after {first:.2f}s")
        check("the stream really took the slow path", total >= GAP * (FRAMES - 1) * 0.8, f"total {total:.2f}s")

        # 2) Everything else keeps the buffered JSON contract.
        plain = urllib.request.Request(
            f"{base}/api/packages/{PKG_ID}/proxy/api/health",
            headers={"Authorization": "Bearer " + token},
        )
        with urllib.request.urlopen(plain, timeout=20) as resp:
            body = json.loads(resp.read() or b"{}")
            plain_type = resp.headers.get("Content-Type", "")
        check("plain request is still JSON", "application/json" in plain_type, plain_type)
        check("plain request body is complete", body.get("kind") == "buffered", json.dumps(body))

        # 3) A target that is not http(s) is refused, not handed to urllib (which
        #    would happily open a file:// URL).
        guard_detail = ""
        try:
            asyncio.run(_stream_package(PKG_ID, fake_port, "file:///etc/passwd", None, {}, "GET"))
            guarded = False
        except PackageError as exc:
            guarded = "http" in str(exc)
            guard_detail = str(exc)
        except Exception as exc:  # noqa: BLE001 - any other error means the guard let it through
            guarded = False
            guard_detail = f"{type(exc).__name__}: {exc}"
        check("non-http proxy targets are refused", guarded, guard_detail)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        fake.shutdown()
        shutil.rmtree(DATA, ignore_errors=True)

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
