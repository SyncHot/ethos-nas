#!/usr/bin/env python3
"""Regression test for share file size limit and non-blocking I/O (issue #1146).

Verifies that uploading a file larger than MAX_SHARE_FILE_SIZE returns 413
and that small files are saved correctly with content intact. Uses an isolated
EthOS instance with Playwright-style wait helpers to ensure real async behavior.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DATA = tempfile.mkdtemp(prefix="ethos-share-size-test-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "share-size-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)

from backend.routers.auth import _create_token

USER = "marcin"
BASE_DIR = Path("/home") / USER / "Downloads"
BASE_DIR.mkdir(parents=True, exist_ok=True)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base_url, timeout=30):
    import urllib.request
    import urllib.error

    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(base_url + "/api/system/status", timeout=2)
            return True
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


async def run_tests(port):
    import httpx

    base = f"http://127.0.0.1:{port}"
    token = _create_token("1", USER, "user")
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(base_url=base, timeout=30) as client:
        # Small file upload
        small_content = b"Hello EthOS share test"
        tmp_small = tempfile.NamedTemporaryFile(delete=False)
        tmp_small.write(small_content)
        tmp_small.close()
        try:
            with open(tmp_small.name, "rb") as f:
                resp = await client.post(
                    "/share",
                    headers=headers,
                    files={"files": ("small.txt", f, "application/octet-stream")},
                )
            assert resp.status_code == 200, f"Small upload failed: {resp.status_code}"
            data = resp.json()
            assert data.get("status") == "ok"
            files_saved = data.get("files_saved", [])
            assert len(files_saved) == 1, "No file saved"
            saved_path = Path(files_saved[0])
            assert saved_path.exists(), f"Saved file missing: {saved_path}"
            # Verify content
            read_back = saved_path.read_bytes()
            assert read_back == small_content, "File content mismatch"
            print("PASS: small file uploaded and saved with correct content")
        finally:
            os.unlink(tmp_small.name)

        # Large file upload -> 413
        # Create sparse file >100 MiB
        tmp_large = tempfile.NamedTemporaryFile(delete=False)
        tmp_large_path = tmp_large.name
        tmp_large.close()
        size_bytes = 101 * 1024 * 1024
        os.truncate(tmp_large_path, size_bytes)
        try:
            with open(tmp_large_path, "rb") as f:
                resp = await client.post(
                    "/share",
                    headers=headers,
                    files={"files": ("big.bin", f, "application/octet-stream")},
                )
            assert resp.status_code == 413, f"Expected 413 for oversized file, got {resp.status_code}"
            print("PASS: size limit enforced with 413 for large upload")
        finally:
            os.unlink(tmp_large_path)

        # Verify non-blocking: concurrent health check while uploading
        # Start a slow upload (large sparse file) and check status concurrently
        tmp_slow = tempfile.NamedTemporaryFile(delete=False)
        tmp_slow_path = tmp_slow.name
        tmp_slow.close()
        os.truncate(tmp_slow_path, 50 * 1024 * 1024)  # 50 MiB sparse
        try:

            async def upload():
                with open(tmp_slow_path, "rb") as f:
                    r = await client.post(
                        "/share",
                        headers=headers,
                        files={"files": ("slow.bin", f, "application/octet-stream")},
                    )
                return r.status_code

            async def health():
                # Health check should return quickly even during upload
                start = time.time()
                r = await client.get("/api/system/status")
                elapsed = time.time() - start
                # 401 is expected for unauthenticated? Actually status is public.
                # We just measure latency.
                return elapsed

            t1 = asyncio.create_task(upload())
            # Give upload a moment to start
            await asyncio.sleep(0.2)
            elapsed = await health()
            await t1
            assert elapsed < 2.0, f"Health check blocked by upload: {elapsed}s"
            print(f"PASS: concurrent health check returned in {elapsed:.3f}s (non-blocking)")
        finally:
            os.unlink(tmp_slow_path)

    return True


def main():
    port = free_port()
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
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_ready(f"http://127.0.0.1:{port}"):
            print("FAIL: server did not become ready")
            return 1
        ok = asyncio.run(run_tests(port))
        return 0 if ok else 1
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(BASE_DIR, ignore_errors=True)
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
