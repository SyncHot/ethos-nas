#!/usr/bin/env python3
"""Downloads — link probe endpoint (ethos-nas#176).

`POST /api/downloads/tasks/probe` HEAD-probes a pasted link before it becomes
a task and answers `{size, name, content_type, hoster, needs_provider}`.

Covers:
  * unit: the pure header parser (`download_urls.parse_probe_headers`),
    `is_premium_hoster`, the per-hop SSRF guard and the redirect cap
  * API (isolated instance + local fixture HTTP server): 200 with
    Content-Length/Content-Disposition, HEAD→GET Range fallback on 405,
    404 mapping, private/loopback target → 403 for non-admins, non-http(s)
    schemes → 400, missing JWT → 401, per-user rate limit → 429

Run:  .venv/bin/python tests/test_download_probe.py
"""

import base64
import hashlib
import hmac
import http.client
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Must be set before backend.config is imported (unit part imports the router).
_DATA = tempfile.mkdtemp(prefix="ethos-download-probe-")
os.environ.setdefault("ETHOS_DATA_DIR", _DATA)
os.environ.setdefault("ETHOS_JWT_SECRET", "probe-test-secret")

import backend.routers.downloads as downloads_router  # noqa: E402
from backend.services import download_providers as providers  # noqa: E402
from backend.services import download_urls  # noqa: E402

SECRET = "downloads-test-secret"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ── Fixture HTTP server ──────────────────────────────────────────────────────


class _ProbeHandler(http.server.BaseHTTPRequestHandler):
    """Serves the probe fixture: a file, a HEAD-refusing path, a 404."""

    def log_message(self, *args):
        return

    def _respond(self, with_body: bool) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/file.bin":
            self.send_response(200)
            self.send_header("Content-Length", "12345")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="probe-file.bin"')
            self.end_headers()
            if with_body:
                self.wfile.write(b"x" * 64)
        elif path == "/nobody":
            if self.command == "HEAD":
                self.send_response(405)
                self.send_header("Allow", "GET")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Length", "777")
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                if with_body:
                    self.wfile.write(b"y" * 64)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_HEAD(self):
        self._respond(False)

    def do_GET(self):
        self._respond(True)


# ── Unit part ────────────────────────────────────────────────────────────────


def unit_parser() -> None:
    print("unit: parse_probe_headers")
    headers = {
        "Content-Length": "12345",
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="probe-file.bin"',
    }
    out = download_urls.parse_probe_headers("https://example.com/some/path", headers)
    check("size from Content-Length", out["size"] == 12345, str(out))
    check("name from Content-Disposition", out["name"] == "probe-file.bin", str(out))
    check("content_type base mime", out["content_type"] == "application/octet-stream", str(out))

    out = download_urls.parse_probe_headers("https://example.com/dir/file.mkv", {})
    check("missing headers → size None", out["size"] is None, str(out))
    check("missing headers → name from URL", out["name"] == "file.mkv", str(out))
    check("missing headers → content_type ''", out["content_type"] == "", str(out))

    out = download_urls.parse_probe_headers(
        "https://example.com/x",
        {"Content-Length": "abc", "Content-Type": "text/html; charset=utf-8"},
    )
    check("invalid Content-Length → None", out["size"] is None, str(out))
    check("charset param stripped", out["content_type"] == "text/html", str(out))

    out = download_urls.parse_probe_headers(
        "https://example.com/x",
        {"Content-Disposition": "attachment; filename*=UTF-8''czyste%20nazwa.mkv"},
    )
    check("RFC 5987 filename* decoded", out["name"] == "czyste%20nazwa.mkv", str(out))

    # Case-insensitive lookup (http.client.HTTPMessage is case-insensitive;
    # plain dicts must work too for the unit tests).
    out = download_urls.parse_probe_headers("https://example.com/x", {"content-length": "42"})
    check("case-insensitive headers", out["size"] == 42, str(out))


def unit_hoster_flags() -> None:
    print("unit: is_premium_hoster")
    check("rapidgator → True", providers.is_premium_hoster("https://rapidgator.net/file/abc/x.mkv"))
    check("sub.mega.nz → True", providers.is_premium_hoster("https://sub.mega.nz/file/x"))
    check("example.com → False", not providers.is_premium_hoster("https://example.com/x"))
    check("empty → False", not providers.is_premium_hoster(""))


def unit_ssrf_guard() -> None:
    print("unit: probe SSRF guard + redirect cap")
    # Admin bypasses the guard entirely.
    try:
        downloads_router._probe_guard_host("http://127.0.0.1/x", admin=True)
        check("admin: private target allowed", True)
    except downloads_router._ProbeBlockedError as exc:
        check("admin: private target allowed", False, str(exc))

    # Non-admin: loopback is blocked without any network access (literal IP).
    try:
        downloads_router._probe_guard_host("http://127.0.0.1/x", admin=False)
        check("non-admin: loopback blocked", False, "no exception raised")
    except downloads_router._ProbeBlockedError:
        check("non-admin: loopback blocked", True)
    except Exception as exc:  # noqa: BLE001
        check("non-admin: loopback blocked", False, f"wrong exception: {exc!r}")

    try:
        downloads_router._probe_guard_host("http://10.0.0.5/x", admin=False)
        check("non-admin: RFC1918 blocked", False, "no exception raised")
    except downloads_router._ProbeBlockedError:
        check("non-admin: RFC1918 blocked", True)
    except Exception as exc:  # noqa: BLE001
        check("non-admin: RFC1918 blocked", False, f"wrong exception: {exc!r}")

    # Public literal IP passes (getaddrinfo needs no DNS for a literal).
    try:
        downloads_router._probe_guard_host("http://93.184.216.34/x", admin=False)
        check("non-admin: public IP allowed", True)
    except Exception as exc:  # noqa: BLE001
        check("non-admin: public IP allowed", False, f"{exc!r}")

    # Redirect hop cap applies even to admins.
    handler = downloads_router._ProbeRedirectHandler(admin=True)
    handler.hops = downloads_router._PROBE_MAX_REDIRECTS
    req = urllib.request.Request("https://example.com/x")
    fp: io.BytesIO = io.BytesIO()
    resp_headers = http.client.HTTPMessage()
    try:
        handler.redirect_request(req, fp, 302, "Found", resp_headers, "https://example.com/y")
        check("redirect cap enforced", False, "no exception raised")
    except downloads_router._ProbeBlockedError:
        check("redirect cap enforced", True)

    # A non-admin redirect hop to a private target is blocked at the hop.
    handler = downloads_router._ProbeRedirectHandler(admin=False)
    try:
        handler.redirect_request(req, fp, 302, "Found", resp_headers, "http://127.0.0.1/next")
        check("redirect hop guard", False, "no exception raised")
    except downloads_router._ProbeBlockedError:
        check("redirect hop guard", True)


def unit_rate_limiter() -> None:
    print("unit: probe rate limiter")
    user = f"unit-user-{time.time_ns()}"
    for i in range(downloads_router._PROBE_MAX_PER_WINDOW):
        if downloads_router._probe_rate_limited(user):
            check(f"rate limit budget ({downloads_router._PROBE_MAX_PER_WINDOW} probes)", False, f"early at {i}")
            return
    check(f"rate limit budget ({downloads_router._PROBE_MAX_PER_WINDOW} probes)", True)
    check("over budget → limited", downloads_router._probe_rate_limited(user))


# ── API part ─────────────────────────────────────────────────────────────────


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str, username: str | None = None) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": username or f"dl-{role}",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base: str, method: str, path: str, token: str | None = None, body=None) -> tuple[int, Any, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        return exc.code, parsed, dict(exc.headers)


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            status, _body, _headers = _call(base, "GET", "/api/system/status")
        except OSError:
            status = 0
        if status == 401:
            return True
        time.sleep(0.3)
    return False


def api_tests() -> None:
    print("API: POST /api/downloads/tasks/probe")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ethos-probe-instance-"))
    log_path = data_dir / "server.log"
    env = {
        **os.environ,
        "ETHOS_PORT": str(port),
        "ETHOS_DATA_DIR": str(data_dir),
        "ETHOS_JWT_SECRET": SECRET,
    }
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    fixture_port = _free_port()
    fixture = http.server.ThreadingHTTPServer(("127.0.0.1", fixture_port), _ProbeHandler)
    fixture_thread = threading.Thread(target=fixture.serve_forever, daemon=True)
    fixture_thread.start()
    fixture_url = f"http://127.0.0.1:{fixture_port}"

    admin = _token("admin")
    user = _token("user")
    spam_admin = _token("admin", username="dl-probe-spam")

    try:
        if not _wait_ready(base, proc):
            check("instance boots", False, f"see {log_path}")
            return
        check("instance boots", True)

        # 1. No JWT → 401 (global auth middleware).
        status, _body, _headers = _call(
            base, "POST", "/api/downloads/tasks/probe", body={"url": fixture_url + "/file.bin"}
        )
        check("missing JWT → 401", status == 401, f"got {status}")

        # 2. Admin probes a direct file: size/name/content_type from headers.
        status, body, _headers = _call(
            base, "POST", "/api/downloads/tasks/probe", admin, {"url": fixture_url + "/file.bin"}
        )
        check(
            "probe 200 → full payload",
            status == 200
            and isinstance(body, dict)
            and body.get("size") == 12345
            and body.get("name") == "probe-file.bin"
            and body.get("content_type") == "application/octet-stream"
            and body.get("hoster") is False
            and body.get("needs_provider") is False,
            f"got {status} {body}",
        )

        # 3. HEAD refused (405) → GET Range fallback still answers.
        status, body, _headers = _call(
            base, "POST", "/api/downloads/tasks/probe", admin, {"url": fixture_url + "/nobody"}
        )
        check(
            "HEAD 405 → GET Range fallback",
            status == 200 and isinstance(body, dict) and body.get("size") == 777,
            f"got {status} {body}",
        )

        # 4. 404 from the host maps to a readable 404.
        status, body, _headers = _call(
            base, "POST", "/api/downloads/tasks/probe", admin, {"url": fixture_url + "/missing"}
        )
        check(
            "host 404 → 404 with detail",
            status == 404 and isinstance(body, dict) and bool(body.get("detail")),
            f"got {status} {body}",
        )

        # 5. Non-admin probing a private/loopback target → 403 (SSRF guard).
        status, body, _headers = _call(
            base, "POST", "/api/downloads/tasks/probe", user, {"url": fixture_url + "/file.bin"}
        )
        check("non-admin private target → 403", status == 403, f"got {status} {body}")

        # 6. Non-http(s) schemes and garbage → readable 400.
        for bad in ("ftp://example.com/x", "magnet:?xt=urn:btih:abc", "not a url"):
            status, _body, _headers = _call(base, "POST", "/api/downloads/tasks/probe", admin, {"url": bad})
            check(f"scheme/garbage {bad.split(':')[0][:12]!r} → 400", status == 400, f"got {status}")

        # 7. Per-user rate limit: the spammer burns the budget and gets 429.
        # Admin token so the private-target guard does not mask the fixture's
        # 404 (rejected attempts count toward the budget too — see check 5).
        codes = []
        last_headers: dict = {}
        for _ in range(downloads_router._PROBE_MAX_PER_WINDOW + 2):
            status, _body, last_headers = _call(
                base, "POST", "/api/downloads/tasks/probe", spam_admin, {"url": fixture_url + "/missing"}
            )
            codes.append(status)
        # h11 sends header names lowercased — compare case-insensitively.
        has_retry_after = any(str(k).lower() == "retry-after" for k in last_headers)
        check(
            "rate limit → 429 after budget",
            codes[-1] == 429 and codes[0] == 404 and has_retry_after,
            f"codes={codes} headers={last_headers}",
        )
    finally:
        fixture.shutdown()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main() -> int:
    unit_parser()
    unit_hoster_flags()
    unit_ssrf_guard()
    unit_rate_limiter()
    api_tests()

    failed = [name for name, ok, _detail in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
