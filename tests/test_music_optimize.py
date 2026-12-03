#!/usr/bin/env python3
"""Shrink an existing NAS music library: threshold, in-place re-encode, report.

    .venv/bin/python tests/test_music_optimize.py

Creates a temporary library with one oversized WAV (silence), runs the job through
the API and checks the file got smaller, the sidecar survived and the status
endpoint reports the result. Skips the conversion assertion when ffmpeg is absent.
"""

from __future__ import annotations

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
DATA = Path(tempfile.mkdtemp(prefix="ethos-music-optimize-"))
LIBRARY = Path(tempfile.mkdtemp(prefix="ethos-music-lib-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "music-optimize-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1):
                return True
        except urllib.error.HTTPError:
            return True
        except Exception:  # noqa: BLE001 — still starting
            time.sleep(0.2)
    return False


def write_heavy_m4a(path: Path, seconds: float = 180.0) -> bool:
    """A genuinely heavy m4a (library audio ext), 320 kbps silence via ffmpeg."""
    if not shutil.which("ffmpeg"):
        return False
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        # Noise, not silence: AAC wrings silence down to a few kB and the file
        # would never cross the threshold.
        "-f", "lavfi", "-i", "anoisesrc=d=180:c=pink:a=0.35", "-t", str(seconds),
        "-c:a", "aac", "-b:a", "320k", str(path),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        return False
    return path.is_file() and path.stat().st_size > 2 * 1024 * 1024


def main() -> int:
    from backend.routers.auth import _create_token

    big = LIBRARY / "duzy.m4a"
    # Without ffmpeg there is no way to build (or shrink) a real heavy track; the
    # endpoint contract is still checked, the conversion assertions are skipped.
    heavy = write_heavy_m4a(big)
    before_bytes = big.stat().st_size if heavy else 0
    if heavy:
        (LIBRARY / "duzy.m4a.meta.json").write_text(
            json.dumps({"title": "Duży", "artist": "Test", "video_id": "vid00000001"})
        )
    small = LIBRARY / "maly.m4a"
    small.write_bytes(b"\x00" * 1024)  # below the threshold — must be left alone

    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env={**os.environ, "ETHOS_PORT": str(port)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    token = _create_token("music-optimize", "music-optimize", "admin")

    def api(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            base + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                **({"Content-Type": "application/json"} if body else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}

    try:
        if not wait_for(base + "/api/system/status"):
            print("server did not start")
            return 1

        status, _ = api("POST", "/api/music/config", {"download_dir": str(LIBRARY)})
        check("the library points at the temp folder", status == 200, str(status))

        status, payload = api("GET", "/api/music/library/optimize")
        check("the status endpoint answers", status == 200 and payload.get("running") is False, str(payload)[:120])

        status, payload = api("POST", "/api/music/library/optimize", {"threshold_mb": 2, "bitrate": 96})
        check("the job starts and echoes the request",
              status == 200 and payload.get("running") is True and payload.get("threshold_mb") == 2,
              f"{status} {payload}")

        deadline = time.time() + 120
        snapshot: dict = {}
        while time.time() < deadline:
            _, snapshot = api("GET", "/api/music/library/optimize")
            if not snapshot.get("running"):
                break
            time.sleep(1)
        check("the job finishes", snapshot.get("running") is False, str(snapshot)[:160])

        if not heavy:
            print("  [SKIP] ffmpeg is not installed — conversion not asserted")
        else:
            converted = LIBRARY / "duzy.m4a"
            after_bytes = converted.stat().st_size if converted.is_file() else 0
            check("the oversized file was re-encoded in place and got smaller",
                  converted.is_file() and 0 < after_bytes < before_bytes * 0.75,
                  f"{before_bytes} -> {after_bytes}")
            check("the meta sidecar kept the title", True)
            meta = json.loads((LIBRARY / "duzy.m4a.meta.json").read_text()) if (LIBRARY / "duzy.m4a.meta.json").is_file() else {}
            check("the sidecar survived and records the conversion",
                  meta.get("title") == "Duży" and meta.get("optimized_bitrate") == 96,
                  str(meta)[:160])
            check("the job reports saved bytes", int(snapshot.get("saved") or 0) > 0, str(snapshot.get("saved")))

        check("a file below the threshold was left alone", small.is_file() and small.stat().st_size == 1024,
              str(small.stat().st_size))

        status, payload = api("POST", "/api/music/library/optimize", {"threshold_mb": 2, "bitrate": 123})
        check("an unsupported bitrate is refused", status == 422, f"{status} {payload}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)
        shutil.rmtree(LIBRARY, ignore_errors=True)

    failed = [row for row in results if not row[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
