#!/usr/bin/env python3
"""Unit tests for backend/services/download_transfer.py (local HTTP server).

Run:  .venv/bin/python tests/test_download_transfer.py
"""

import http.client
import http.server
import io
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.download_transfer import (  # noqa: E402
    FAST_FAIL_CONNECT_FAILURES,
    MAX_REDIRECTS,
    MAX_TRANSFER_RETRIES,
    RETRYABLE_NET_ERRORS,
    RedirectBlockedError,
    _GuardedRedirectHandler,
    check_disk_space,
    finalize_part,
    part_path,
    resume_source,
    stream_to_file,
)

_failures = 0


def check(name, ok, detail=""):
    global _failures
    if not ok:
        _failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main() -> int:
    print("download_transfer")
    tmp = tempfile.mkdtemp(prefix="ethos-transfer-test-")
    try:
        # ── Part-file helpers ────────────────────────────────────────────────
        check("part_path appends .part", part_path("/a/b.mkv") == "/a/b.mkv.part")

        dest = os.path.join(tmp, "final.bin")
        with open(part_path(dest), "wb") as fh:
            fh.write(b"abc")
        finalize_part(dest)
        check("finalize moves .part to the final name", os.path.exists(dest) and not os.path.exists(part_path(dest)))
        check("resume_source ignores a missing file", resume_source(os.path.join(tmp, "none.bin")) == 0)

        legacy = os.path.join(tmp, "legacy.bin")
        with open(legacy, "wb") as fh:
            fh.write(b"0123456789")
        check("resume_source adopts a legacy partial", resume_source(legacy) == 10)
        check(
            "adoption renames the legacy file to .part",
            os.path.exists(part_path(legacy)) and not os.path.exists(legacy),
        )

        # ── Disk guard ───────────────────────────────────────────────────────
        check(
            "disk guard allows a small task",
            check_disk_space({"path": os.path.join(tmp, "x.bin"), "size": 1}, {"download_dir": tmp}) == "",
        )

        # ── Streaming against a real HTTP server ─────────────────────────────
        payload = os.urandom(200_000)
        served = os.path.join(tmp, "served.bin")
        with open(served, "wb") as fh:
            fh.write(payload)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=tmp, **kwargs)

            def log_message(self, *args):
                pass

        httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]

        target = os.path.join(tmp, "downloaded.bin")
        state = {"dest": target}
        positions = []
        written = stream_to_file(
            f"http://127.0.0.1:{port}/served.bin", state, 0, threading.Event(), on_chunk=positions.append
        )
        httpd.shutdown()

        check("streamer returns the byte count", written == len(payload), str(written))
        check("streamer writes the served bytes", os.path.exists(target) and Path(target).read_bytes() == payload)
        check("streamer leaves no .part behind", not os.path.exists(part_path(target)))
        check(
            "on_chunk reports monotonic positions",
            positions and positions[-1] == len(payload) and all(b >= a for a, b in zip(positions, positions[1:])),
        )

        # ── Cancellation ─────────────────────────────────────────────────────
        stop = threading.Event()
        stop.set()
        state2 = {"dest": os.path.join(tmp, "cancelled.bin")}
        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv2:
            port2 = srv2.server_address[1]
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            started = time.time()
            out = stream_to_file(f"http://127.0.0.1:{port2}/served.bin", state2, 0, stop)
            srv2.shutdown()
        check(
            "a pre-set stop event returns immediately without writing",
            out == 0 and not os.path.exists(state2["dest"]) and time.time() - started < 5,
        )

        # ── Redirect SSRF guard + per-task headers (ethos-nas#167) ───────────
        guarded_payload = b"guarded-bytes-123"

        class GuardHandler(http.server.BaseHTTPRequestHandler):
            """/redirect → 302 loopback hop; /real serves bytes; /guarded needs
            Referer+Cookie and answers with an RFC 5987 filename*."""

            port = 0  # set once the listening socket exists (fixture convention)

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.port}/real")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/real":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(guarded_payload)))
                    self.end_headers()
                    self.wfile.write(guarded_payload)
                elif self.path == "/guarded":
                    if not (self.headers.get("Referer") and self.headers.get("Cookie")):
                        self.send_response(403)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(guarded_payload)))
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''guarded%20file.bin")
                    self.end_headers()
                    self.wfile.write(guarded_payload)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

        srv3 = socketserver.TCPServer(("127.0.0.1", 0), GuardHandler)
        GuardHandler.port = srv3.server_address[1]
        threading.Thread(target=srv3.serve_forever, daemon=True).start()
        port3 = srv3.server_address[1]
        base3 = f"http://127.0.0.1:{port3}"

        # Default (non-admin): a 302 to loopback must fail without connecting.
        state3 = {"dest": os.path.join(tmp, "redirect-blocked.bin")}
        try:
            stream_to_file(f"{base3}/redirect", state3, 0, threading.Event())
            check("redirect to a private target raises", False, "no exception")
        except RedirectBlockedError:
            check("redirect to a private target raises RedirectBlockedError", True)
        except Exception as exc:  # noqa: BLE001
            check("redirect to a private target raises RedirectBlockedError", False, repr(exc))
        check(
            "blocked redirect writes nothing",
            not os.path.exists(state3["dest"]) and not os.path.exists(part_path(state3["dest"])),
        )
        check("RedirectBlockedError is not retryable", not isinstance(RedirectBlockedError("x"), RETRYABLE_NET_ERRORS))

        # Admin (allow_private) follows the same chain.
        state4 = {"dest": os.path.join(tmp, "redirect-allowed.bin")}
        written3 = stream_to_file(f"{base3}/redirect", state4, 0, threading.Event(), allow_private_redirects=True)
        check(
            "allow_private follows the redirect chain",
            written3 == len(guarded_payload) and Path(state4["dest"]).read_bytes() == guarded_payload,
        )

        # Per-task headers reach the server; missing ones fail with 403.
        state5 = {"dest": os.path.join(tmp, "with-headers.bin")}
        written4 = stream_to_file(
            f"{base3}/guarded",
            state5,
            0,
            threading.Event(),
            headers={"Referer": "https://ref.test/", "Cookie": "session=abc"},
        )
        check(
            "task headers are sent to the server",
            written4 == len(guarded_payload) and Path(state5["dest"]).read_bytes() == guarded_payload,
        )
        try:
            stream_to_file(f"{base3}/guarded", {"dest": os.path.join(tmp, "no-headers.bin")}, 0, threading.Event())
            check("missing required headers → HTTP error", False, "no exception")
        except urllib.error.HTTPError as exc:
            check("missing required headers → HTTP error", exc.code == 403, str(exc.code))

        # Unit: hop cap + per-hop guard + admin exemption.
        req = urllib.request.Request("https://example.com/x")
        handler = _GuardedRedirectHandler(allow_private=False)
        handler.hops = MAX_REDIRECTS
        try:
            handler.redirect_request(
                req, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "https://example.com/y"
            )
            check("redirect hop cap enforced", False, "no exception")
        except RedirectBlockedError:
            check("redirect hop cap enforced", True)
        handler = _GuardedRedirectHandler(allow_private=False)
        try:
            handler.redirect_request(
                req, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "http://127.0.0.1/next"
            )
            check("per-hop guard blocks loopback", False, "no exception")
        except RedirectBlockedError:
            check("per-hop guard blocks loopback", True)
        handler = _GuardedRedirectHandler(allow_private=True)
        try:
            out_req = handler.redirect_request(
                req, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "http://127.0.0.1/next"
            )
            check("admin hop to loopback allowed", out_req is not None)
        except Exception as exc:  # noqa: BLE001
            check("admin hop to loopback allowed", False, repr(exc))
        srv3.shutdown()

        # ── Transfer-retry visibility + fast-fail (ethos-nas#512) ────────────
        # A dead host (connection refused at 0 bytes) must fail after
        # FAST_FAIL_CONNECT_FAILURES attempts instead of burning the full
        # MAX_TRANSFER_RETRIES backoff (~3.5 min), reporting each attempt via
        # on_retry so the task record can show "retrying connection n/10".
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        retry_calls = []
        started = time.time()
        try:
            stream_to_file(
                f"http://127.0.0.1:{dead_port}/nope.bin",
                {"dest": os.path.join(tmp, "dead.bin")},
                0,
                threading.Event(),
                on_retry=lambda a, m, e: retry_calls.append((a, m, str(e))),
            )
            check("dead host fast-fails", False, "no exception")
        except urllib.error.URLError:
            check("dead host fast-fails with URLError", True)
        except Exception as exc:  # noqa: BLE001
            check("dead host fast-fails with URLError", False, repr(exc))
        elapsed = time.time() - started
        check(
            "fast-fail stops before the full retry budget",
            len(retry_calls) == FAST_FAIL_CONNECT_FAILURES - 1 and elapsed < 60,
            f"on_retry×{len(retry_calls)} in {elapsed:.1f}s (budget would be {MAX_TRANSFER_RETRIES} retries)",
        )
        check(
            "on_retry reports attempt number and max",
            all(a == i + 1 and m == MAX_TRANSFER_RETRIES for i, (a, m, _e) in enumerate(retry_calls)),
            str(retry_calls),
        )

        # A mid-download stall (bytes already flowing) keeps the full retry
        # budget: the server drops after 10 of 100 bytes, then serves the rest
        # via Range — the transfer must complete and not fast-fail.
        stall_payload = b"0123456789" * 10
        stall_state = {"served": False}

        class StallHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                if not stall_state["served"]:
                    # First attempt: advertise 100 bytes, send 10, drop.
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(stall_payload)))
                    self.end_headers()
                    self.wfile.write(stall_payload[:10])
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    # Retry: serve the remainder (206 + Range) or the whole file.
                    start = 10 if rng else 0
                    body = stall_payload[start:]
                    self.send_response(206 if rng else 200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                stall_state["served"] = True

        srv4 = socketserver.TCPServer(("127.0.0.1", 0), StallHandler)
        threading.Thread(target=srv4.serve_forever, daemon=True).start()
        stall_retries = []
        state6 = {"dest": os.path.join(tmp, "stalled.bin")}
        written5 = stream_to_file(
            f"http://127.0.0.1:{srv4.server_address[1]}/file.bin",
            state6,
            0,
            threading.Event(),
            on_retry=lambda a, m, e: stall_retries.append(a),
        )
        srv4.shutdown()
        check(
            "mid-download stall retries and completes",
            written5 == len(stall_payload)
            and Path(state6["dest"]).read_bytes() == stall_payload
            and stall_retries == [1],
            f"written={written5} retries={stall_retries}",
        )

        # Router view: the task record exposes the transfer-retry fields (#512).
        from backend.routers.downloads import _public  # noqa: E402

        view = _public(
            {
                "id": "t1",
                "url": "http://x/y",
                "name": "y",
                "status": "downloading",
                "_transfer_retry": 3,
                "_transfer_error": "Connection refused",
            }
        )
        check(
            "task view exposes transfer_retry/transfer_error/transfer_max",
            view.get("transfer_retry") == 3
            and view.get("transfer_error") == "Connection refused"
            and view.get("transfer_max") == MAX_TRANSFER_RETRIES,
            str({k: view.get(k) for k in ("transfer_retry", "transfer_error", "transfer_max")}),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{'FAIL' if _failures else 'OK'} — {_failures} failure(s)")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
