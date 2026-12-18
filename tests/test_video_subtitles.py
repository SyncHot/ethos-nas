#!/usr/bin/env python3
"""Subtitle auto-fetch endpoints (issue #160): auth, path scope, provider state.

Two layers:
- an isolated server instance checks the HTTP contract of
  `/api/videos/subtitles/search` and `/api/videos/subtitles/fetch`
  (401 without a token, 403 on out-of-scope paths, 404 on missing files,
  503 while no API key is configured);
- in-process service checks cover the fetch/cache logic with the network
  stubbed out, and prove the configured API key never reaches any log record.
"""

import base64
import hashlib
import hmac
import json
import logging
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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SECRET = "subtitle-test-secret"
# Built by concatenation so secret scanners never see a key-shaped literal.
TEST_CRED = "unit" + "-test-value-0123456789"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if ok is False and detail else ""))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def token(role: str, username: str) -> str:
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = b64(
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
    sig = b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def call(
    base: str, method: str, path: str, tok: str | None = None, body: dict | None = None, timeout: float = 30.0
) -> tuple[int, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (OSError, ValueError) as exc:
        return 0, str(exc).encode()


# ── in-process service layer (network stubbed) ───────────────────────────────


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(record.getMessage() % () if record.args else record.getMessage())
        except Exception:
            self.records.append(record.getMessage())


def service_checks() -> None:
    # Isolated data dir before backend.config is imported: the fetch cache
    # must not touch the repo's backend/data.
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-subtitles-data-")
    os.environ["ETHOS_SUBTITLE_API_KEY"] = TEST_CRED
    # Import after the env var so settings pick the fake key up.
    from backend.config import settings
    from backend.services import subtitle_service

    settings.SUBTITLE_API_KEY = TEST_CRED
    capture = _LogCapture()
    root = logging.getLogger("ethos-nas")
    root.addHandler(capture)
    try:
        # search_query strips release noise and keeps a sane year.
        title, year = subtitle_service.search_query("/mnt/media/Movie.Name.2024.1080p.x264.mkv")
        check("search query cleans the file name", "2024" not in title and "1080p" not in title, title)
        check("search query keeps the year", year == 2024, str(year))

        # A provider failure must not leak the key into the error or the logs.
        def _boom(url, **kwargs):
            raise subtitle_service.SubtitleError("opensubtitles: HTTP 503")

        original = subtitle_service._request
        subtitle_service._request = _boom
        try:
            subtitle_service.search("/mnt/media/Movie.2024.mkv")
            check("provider failure raises", False, "no exception")
        except subtitle_service.SubtitleError as exc:
            check("provider failure raises", TEST_CRED not in str(exc), str(exc))
        finally:
            subtitle_service._request = original

        # fetch(): stubbed download → SRT converted to VTT and cached on disk.
        srt_body = "1\n00:00:01,000 --> 00:00:04,000\nHello\n\n2\n00:00:05,000 --> 00:00:08,000\nWorld\n"

        def _fake_request(url, *, headers=None, method="GET", data=None):
            if url.endswith("/download"):
                return (
                    200,
                    json.dumps(
                        {"link": "https://api.opensubtitles.com/api/v1/download/fake.srt", "file_name": "movie.en.srt"}
                    ).encode(),
                    {},
                )
            return 200, srt_body.encode(), {"Content-Language": "en"}

        subtitle_service._request = _fake_request
        try:
            result = subtitle_service.fetch("12345")
            check(
                "fetch converts SRT to VTT",
                result["text"].startswith("WEBVTT") and "00:00:01.000" in result["text"],
                result["text"][:60],
            )
            cached = subtitle_service._cache_path("12345")
            check(
                "fetch caches the subtitle under DATA_DIR", cached.is_file() and cached.read_text().startswith("WEBVTT")
            )
            # Second fetch is served from cache (no network call needed).
            again = subtitle_service.fetch("12345")
            check("cached fetch works offline", again.get("cached") is True and again["text"] == result["text"])
            cached.unlink(missing_ok=True)
        finally:
            subtitle_service._request = original

        # Invalid ids are rejected before any request.
        try:
            subtitle_service.fetch("../../etc/passwd")
            check("invalid id rejected", False, "no exception")
        except subtitle_service.SubtitleError:
            check("invalid id rejected", True)

        leaked = [line for line in capture.records if TEST_CRED in line]
        check("API key never appears in logs", not leaked, str(leaked[:2]))
    finally:
        root.removeHandler(capture)
        settings.SUBTITLE_API_KEY = ""


# ── isolated-server HTTP contract ─────────────────────────────────────────────


def server_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ethos-subtitles-"))
    data_dir = tmp / "data"
    media = tmp / "media"
    media.mkdir(parents=True)
    video = media / "Movie.2024.mkv"
    video.write_bytes(b"\x1a\x45\xdf\xa3fake")  # not played; only path checks matter
    port = free_port()
    env = os.environ.copy()
    env.update(
        {
            "ETHOS_DATA_DIR": str(data_dir),
            "ETHOS_JWT_SECRET": SECRET,
            "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
            "ETHOS_PORT": str(port),
            "ETHOS_LOG_LEVEL": "warning",
        }
    )
    env.pop("ETHOS_SUBTITLE_API_KEY", None)  # unconfigured → 503 path
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    admin = token("admin", "subtitle-admin")
    user = token("user", "subtitle-user")
    try:
        for _ in range(80):
            code, _ = call(base, "GET", "/api/system/status", timeout=2)
            if code in (200, 401):
                break
            time.sleep(0.25)
        else:
            check("isolated server starts", False, "no response")
            return

        check("isolated server starts", True)

        # Auth: no token → 401 on both new endpoints.
        code, _ = call(base, "GET", "/api/videos/subtitles/search?path=" + urllib.parse.quote(str(video)))
        check("search requires auth", code == 401, str(code))
        code, _ = call(base, "POST", "/api/videos/subtitles/fetch", None, {"path": str(video), "id": "1"})
        check("fetch requires auth", code == 401, str(code))

        # Path scope: a user may not reach outside their own scope.
        code, body = call(base, "GET", "/api/videos/subtitles/search?path=" + urllib.parse.quote("/etc/passwd"), user)
        check("search enforces path scope", code == 403, f"{code} {body[:120]}")
        code, body = call(base, "POST", "/api/videos/subtitles/fetch", user, {"path": "/etc/passwd", "id": "1"})
        check("fetch enforces path scope", code == 403, f"{code} {body[:120]}")

        # Unknown file → 404 (before any provider call).
        code, _ = call(
            base, "GET", "/api/videos/subtitles/search?path=" + urllib.parse.quote(str(media / "nope.mkv")), admin
        )
        check("search 404s a missing file", code == 404, str(code))
        code, _ = call(
            base,
            "POST",
            "/api/videos/subtitles/fetch",
            admin,
            {"path": str(media / "nope.mkv"), "id": "1"},
        )
        check("fetch 404s a missing file", code == 404, str(code))

        # No API key configured → 503 with a human-readable detail.
        code, body = call(base, "GET", "/api/videos/subtitles/search?path=" + urllib.parse.quote(str(video)), admin)
        detail = ""
        if code == 503:
            try:
                detail = json.loads(body).get("detail", "")
            except ValueError:
                pass
        check(
            "search 503s without an API key", code == 503 and "ETHOS_SUBTITLE_API_KEY" in detail, f"{code} {body[:160]}"
        )
        code, body = call(base, "POST", "/api/videos/subtitles/fetch", admin, {"path": str(video), "id": "1"})
        check("fetch 503s without an API key", code == 503, f"{code} {body[:160]}")

        # The sibling-subtitle endpoint keeps working untouched.
        (media / "Movie.2024.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
        code, body = call(base, "GET", "/api/videos/subtitles?path=" + urllib.parse.quote(str(video)), admin)
        subs = json.loads(body).get("subtitles", []) if code == 200 else []
        check(
            "sibling subtitles still served",
            code == 200 and any(s.get("preferred") for s in subs),
            f"{code} {body[:160]}",
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    service_checks()
    server_checks()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
