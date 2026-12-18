#!/usr/bin/env python3
"""Streaming engine routing tests (#170) — loopback stub for ethos-download-engine.

No server and no real yt-dlp: a stub engine HTTP server on a free port stands
in for the ``ethos-download-engine`` package and ``package_client``'s
availability/port lookups are pointed at it (same pattern as
``test_photos_ml_service.py``). Covers:

  A. Pure routing decisions — parse_source('engine:<id>'), is_streaming_url
     (.m3u8/.mpd + known services), select_engine_route (explicit/direct/auto).
  B. Loopback client — resolve/download/status happy paths, engine 500 →
     EngineError, package not installed → EngineMissing, timeout → EngineMissing.
  C. Delegated worker — /status polling syncs progress, finished → completed
     with the engine's path/name, error → RuntimeError, cancelled → canceled,
     stop event → best-effort /cancel.
  D. Router add_task — explicit engine without the package → 503 install hint;
     auto-detected streaming URL without the package → legacy fallback;
     resolve direct → normal http task (downloaded from the stub);
     resolve non-direct → delegated engine task run to completion;
     engine failure during resolve → 502.

Self-cleaning: state lives in a temp DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_download_engine_routing.py
"""

import asyncio
import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate state before any backend import resolves settings.DATA_DIR.
_OWN_DATA = not os.environ.get("ETHOS_DATA_DIR")
if _OWN_DATA:
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-engine170-")
os.environ.setdefault("ETHOS_JWT_SECRET", "test-secret")

import backend.routers.downloads as downloads  # noqa: E402
import backend.services.download_config as download_config  # noqa: E402
import backend.services.download_engine_client as stream_engine  # noqa: E402
import backend.services.download_providers as providers  # noqa: E402
from backend.services import package_client, path_scope  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


FILE_BYTES = b"stub-engine-payload-" * 64


# ── stub engine (stands in for the ethos-download-engine package service) ───


class _StubState:
    def __init__(self):
        self.resolve_payload = {"id": "res1", "title": "T", "direct": False}
        self.resolve_status = 200  # non-200 → {"error": …} like the engine
        self.resolve_error = "extractor failed"
        self.delay = 0.0  # seconds to sleep before answering
        self.downloads = {}  # id → {"script": [snapshots], "i": n, ...}
        self.default_script: list[dict] | None = None  # script for /download records
        self.cancel_calls = []
        self.download_calls = []


class _StubEngine(http.server.BaseHTTPRequestHandler):
    # Bound per-instance by _StubbedEngine (type() subclass); never None there.
    state: _StubState = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass

    def handle_error(self, request, client_address):  # noqa: N802, ARG002
        # Client disconnects (e.g. the timeout test aborting a slow reply)
        # are expected noise in a stub — never crash the server thread.
        pass

    def _send(self, obj, status=200):
        if self.state.delay:
            time.sleep(self.state.delay)
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _bytes(self, data, status=200):
        if self.state.delay:
            time.sleep(self.state.delay)
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self._send(
                {
                    "ok": True,
                    "version": "1.0.0",
                    "yt_dlp": "2026.10.26",
                    "ffmpeg": True,
                    "active": len(self.state.downloads),
                }
            )
        elif path == "/status":
            query = urllib.parse.parse_qs(parsed.query)
            dl_id = (query.get("id") or [""])[0]
            rec = self.state.downloads.get(dl_id)
            if rec is None:
                self._send({"error": "unknown download"}, status=404)
                return
            script = rec.get("script") or []
            idx = min(rec.get("i", 0), max(len(script) - 1, 0))
            rec["i"] = rec.get("i", 0) + 1
            snap = dict(script[idx]) if script else {"status": "queued"}
            snap.setdefault("id", dl_id)
            self._send(snap)
        elif path in ("/file.bin", "/stream/master.m3u8"):
            self._bytes(FILE_BYTES)
        else:
            self._send({"error": "not found"}, status=404)

    def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode() or "{}")
        except ValueError:
            body = {}
        path = urllib.parse.urlparse(self.path).path
        if path == "/resolve":
            if self.state.resolve_status != 200:
                self._send({"error": self.state.resolve_error}, status=self.state.resolve_status)
            else:
                self._send(self.state.resolve_payload)
        elif path == "/download":
            dl_id = f"dl{len(self.state.downloads) + 1:04d}"
            self.state.download_calls.append({"url": body.get("url"), "dir": body.get("dir"), "stem": body.get("stem")})
            script = list(self.state.default_script) if self.state.default_script else [{"status": "queued"}]
            self.state.downloads[dl_id] = {"script": script, "i": 0}
            self._send({"id": dl_id, "status": "queued"}, status=202)
        elif path == "/cancel":
            dl_id = str(body.get("id") or "")
            self.state.cancel_calls.append(dl_id)
            rec = self.state.downloads.get(dl_id)
            self._send(rec["script"][-1] if rec and rec.get("script") else {"status": "cancelled"})
        else:
            self._send({"error": "not found"}, status=404)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_ORIG_AVAILABLE = package_client.is_available
_ORIG_PORT = package_client.service_port


class _StubbedEngine:
    """Points package_client at a local stub engine; restores the lookups on exit."""

    def __init__(self):
        self.state = _StubState()
        self.port = _free_port()
        handler = type("BoundStub", (_StubEngine,), {"state": self.state})
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        package_client.is_available = lambda pkg_id: True
        package_client.service_port = lambda pkg_id: self.port
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._server.shutdown()
        self._server.server_close()
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT
        return False


def _engine_task(download_id: str, target_dir: str) -> dict:
    """A persisted-shaped delegated engine task (as add_task/pump would hold it)."""
    return {
        "id": "task_engine_1",
        "url": "https://www.youtube.com/watch?v=abc",
        "name": "video.mp4",
        "path": target_dir,
        "kind": "engine",
        "owner": "system",
        "source": "engine:ethos-download-engine",
        "_engine_id": download_id,
        "category": "",
        "status": "downloading",
        "size": 0,
        "downloaded": 0,
        "speed": 0,
        "error": "",
        "created_at": 1.0,
        "started_at": 1.0,
        "finished_at": 0,
    }


def _drive_add_task(payload, wait_terminal=True, timeout=25.0) -> tuple[dict, dict]:
    """Run add_task on a fresh event loop and (optionally) wait for a terminal status.

    Returns ``(public_task, final_task)``; ``final_task`` is ``{}`` when
    ``wait_terminal=False`` (the caller only checks the creation response).
    """

    async def _run():  # inferred tuple[dict, dict] — see the docstring
        with path_scope.system_scope():
            out = await downloads.add_task(payload)
            if not wait_terminal:
                return out, {}
            task_id = out["id"]
            deadline = time.time() + timeout
            while time.time() < deadline:
                t = downloads._find(task_id)
                if t and t.get("status") in ("completed", "error", "canceled"):
                    return out, dict(t)
                await asyncio.sleep(0.15)
            final = downloads._find(task_id) or {}
        return out, dict(final)

    result: tuple[dict, dict] = asyncio.run(_run())
    return result


def main() -> int:
    download_dir = tempfile.mkdtemp(prefix="ethos-engine170-dl-")
    with path_scope.system_scope():
        download_config.save_config({"download_dir": download_dir})

    # ── A. Pure routing decisions ────────────────────────────────────────────
    print("A. Source parsing + auto-detection (pure)")
    check(
        "parse_source accepts engine:<id>",
        providers.parse_source("engine:ethos-download-engine") == "engine:ethos-download-engine",
    )
    check(
        "parse_source normalises case",
        providers.parse_source("ENGINE:Ethos-Download-Engine") == "engine:ethos-download-engine",
    )
    try:
        providers.parse_source("engine:nope")
        check("unknown engine rejected", False)
    except providers.SourceError as exc:
        check("unknown engine rejected", "Unknown streaming engine" in str(exc), str(exc))
    check(
        "legacy sources unchanged",
        providers.parse_source("direct") == "direct"
        and providers.parse_source("") == "auto"
        and providers.parse_source("tb7") == "tb7",
    )

    check(
        ".m3u8 path detected (query ignored)",
        providers.is_streaming_url("https://cdn.example.com/hls/master.m3u8?token=***"),
    )
    check(".mpd path detected", providers.is_streaming_url("https://cdn.example.com/dash/stream.mpd"))
    check("youtube host detected", providers.is_streaming_url("https://www.youtube.com/watch?v=x"))
    check("youtu.be short link detected", providers.is_streaming_url("https://youtu.be/x"))
    check("plain file URL not streaming", not providers.is_streaming_url("https://example.com/f.zip"))
    check("lookalike host not streaming", not providers.is_streaming_url("https://notyoutube.com/x"))

    check(
        "explicit engine source routes to engine",
        providers.select_engine_route({}, "https://example.com/f.zip", "engine:ethos-download-engine")
        == (True, "ethos-download-engine"),
    )
    check(
        "direct never uses the engine",
        providers.select_engine_route({}, "https://youtube.com/watch?v=x", "direct") == (False, ""),
    )
    check(
        "auto routes streaming URLs to the engine",
        providers.select_engine_route({}, "https://youtube.com/watch?v=x", "auto") == (True, "ethos-download-engine"),
    )
    check(
        "auto keeps plain URLs off the engine",
        providers.select_engine_route({}, "https://example.com/f.zip", "auto") == (False, ""),
    )
    check(
        "a pinned provider does not use the engine",
        providers.select_engine_route({}, "https://youtube.com/watch?v=x", "tb7") == (False, ""),
    )

    # ── B. Loopback client against the stub engine ───────────────────────────
    print("\nB. Loopback client (stub engine)")
    with _StubbedEngine() as stub:
        stub.state.resolve_payload = {
            "id": "res1",
            "title": "Example",
            "extractor": "generic",
            "direct": True,
            "url": f"http://127.0.0.1:{stub.port}/file.bin",
            "ext": "bin",
            "filename": "Example [res1].bin",
            "filesize": len(FILE_BYTES),
        }
        info = stream_engine.resolve("https://example.com/page")
        check("resolve returns the engine payload", info.get("direct") is True and bool(info.get("url")))

        stub.state.resolve_payload = {"no_id": True}
        try:
            stream_engine.resolve("https://example.com/page")
            check("unusable resolve payload → EngineError", False)
        except stream_engine.EngineError:
            check("unusable resolve payload → EngineError", True)

        stub.state.resolve_status = 500
        stub.state.resolve_error = "extractor exploded"
        try:
            stream_engine.resolve("https://example.com/page")
            check("engine 500 → EngineError with detail", False)
        except stream_engine.EngineError as exc:
            check("engine 500 → EngineError with detail", "extractor exploded" in str(exc), str(exc))
        stub.state.resolve_status = 200

        snap = stream_engine.start_download("https://example.com/page", download_dir, "Example")
        check("start_download returns an engine id", bool(snap.get("id")))
        call = stub.state.download_calls[-1]
        check(
            "start_download forwards url/dir/stem",
            call["url"] == "https://example.com/page" and call["dir"] == download_dir and call["stem"] == "Example",
            str(call),
        )

        status_snap = stream_engine.status(snap["id"])
        check("status returns a snapshot", status_snap.get("status") == "queued")

        # Package not installed → EngineMissing (the 503 install-hint source).
        package_client.is_available = lambda pkg_id: False
        try:
            stream_engine.resolve("https://example.com/page")
            check("package missing → EngineMissing", False)
        except stream_engine.EngineMissing:
            check("package missing → EngineMissing", True)
        package_client.is_available = lambda pkg_id: True

        # Timeout → the call fails as unreachable/missing (never hangs the caller).
        stub.state.delay = 2.0
        orig_timeout = stream_engine.STATUS_TIMEOUT
        stream_engine.STATUS_TIMEOUT = 1
        try:
            stream_engine.status(snap["id"])
            check("slow engine → EngineMissing (timeout)", False)
        except stream_engine.EngineMissing:
            check("slow engine → EngineMissing (timeout)", True)
        finally:
            stream_engine.STATUS_TIMEOUT = orig_timeout
            stub.state.delay = 0.0

        # ── C. Delegated worker ──────────────────────────────────────────────
        print("\nC. Delegated worker (/status polling)")
        orig_interval = downloads.ENGINE_POLL_INTERVAL
        downloads.ENGINE_POLL_INTERVAL = 0.1
        try:
            final_path = os.path.join(download_dir, "Example [res1].mp4")
            Path(final_path).write_bytes(b"x")
            dl_id = snap["id"]
            stub.state.downloads[dl_id]["script"] = [
                {"status": "downloading", "downloaded_bytes": 1024, "total_bytes": 4096, "speed": 512},
                {"status": "downloading", "downloaded_bytes": 3000, "total_bytes": 4096, "speed": 900},
                {
                    "status": "finished",
                    "downloaded_bytes": 4096,
                    "total_bytes": 4096,
                    "speed": 0,
                    "path": final_path,
                    "filename": "Example [res1].mp4",
                    "size": 4096,
                },
            ]
            task = _engine_task(dl_id, download_dir)
            downloads._engine_worker(task, threading.Event())
            check("finished → completed", task.get("status") == "completed", str(task.get("status")))
            check(
                "progress synced from snapshots", task.get("downloaded") == 4096 and task.get("size") == 4096, str(task)
            )
            check(
                "final path/name come from the engine",
                task.get("path") == final_path and task.get("name") == "Example [res1].mp4",
                f"{task.get('path')} / {task.get('name')}",
            )

            # Engine error → RuntimeError with the engine's message.
            err_id = stream_engine.start_download("https://example.com/x", download_dir)["id"]
            stub.state.downloads[err_id]["script"] = [
                {"status": "error", "error": "no formats found"},
            ]
            bad = _engine_task(err_id, download_dir)
            try:
                downloads._engine_worker(bad, threading.Event())
                check("engine error → RuntimeError", False)
            except RuntimeError as exc:
                check("engine error → RuntimeError", "no formats found" in str(exc), str(exc))

            # Engine-side cancel → task canceled.
            canc_id = stream_engine.start_download("https://example.com/y", download_dir)["id"]
            stub.state.downloads[canc_id]["script"] = [{"status": "cancelled"}]
            canc = _engine_task(canc_id, download_dir)
            downloads._engine_worker(canc, threading.Event())
            check("engine cancelled → task canceled", canc.get("status") == "canceled", str(canc.get("status")))

            # Stop event → best-effort /cancel, caller owns the final status.
            stop_id = stream_engine.start_download("https://example.com/z", download_dir)["id"]
            stub.state.downloads[stop_id]["script"] = [
                {"status": "downloading", "downloaded_bytes": 1, "total_bytes": 9},
            ]
            stopped = threading.Event()
            stopper = _engine_task(stop_id, download_dir)

            def _stop_soon():
                time.sleep(0.25)
                stopped.set()

            threading.Thread(target=_stop_soon, daemon=True).start()
            downloads._engine_worker(stopper, stopped)
            check(
                "stop event cancels the engine download best-effort",
                stop_id in stub.state.cancel_calls,
                str(stub.state.cancel_calls),
            )
            check(
                "stop event leaves the status to the caller",
                stopper.get("status") == "downloading",
                str(stopper.get("status")),
            )

            # ── D. Router add_task routing ───────────────────────────────────
            print("\nD. Router add_task (loopback stub)")
            # D1: explicit engine source without the package → 503 install hint.
            package_client.is_available = lambda pkg_id: False
            try:
                _drive_add_task(
                    downloads.AddTaskRequest(
                        url="https://youtube.com/watch?v=abc", source="engine:ethos-download-engine"
                    ),
                    wait_terminal=False,
                )
                check("explicit engine without package → 503", False)
            except downloads.HTTPException as exc:
                check(
                    "explicit engine without package → 503",
                    exc.status_code == 503 and "Packages" in str(exc.detail),
                    str(exc.detail),
                )
            package_client.is_available = lambda pkg_id: True

            # D2: auto-detected streaming URL without the package → legacy fallback.
            package_client.is_available = lambda pkg_id: False
            try:
                out, _t = _drive_add_task(
                    downloads.AddTaskRequest(url=f"http://127.0.0.1:{stub.port}/stream/master.m3u8"),
                    wait_terminal=False,
                )
                check(
                    "auto streaming without package falls back to legacy routing",
                    out.get("kind") == "http" and out.get("source") == "auto",
                    str(out.get("kind")),
                )
            except downloads.HTTPException as exc:
                check(
                    "auto streaming without package falls back to legacy routing",
                    False,
                    f"HTTP {exc.status_code}: {exc.detail}",
                )
            package_client.is_available = lambda pkg_id: True

            # D3: resolve → direct URL → normal http task, downloaded from the stub.
            stub.state.resolve_payload = {
                "id": "res2",
                "title": "Direct",
                "direct": True,
                "url": f"http://127.0.0.1:{stub.port}/file.bin",
                "filename": "Direct.bin",
            }
            out, t = _drive_add_task(
                downloads.AddTaskRequest(url="https://example.com/page", source="engine:ethos-download-engine")
            )
            check(
                "resolve direct → http task with the resolved URL",
                out.get("kind") == "http" and out.get("url", "").endswith("/file.bin"),
                str(out.get("url")),
            )
            check(
                "the direct task runs to completion",
                t.get("status") == "completed",
                f"{t.get('status')} {t.get('error')}",
            )

            # D4: resolve non-direct → delegated engine task run to completion.
            stub.state.resolve_payload = {"id": "res3", "title": "Delegated", "direct": False}
            fin_path = os.path.join(download_dir, "Delegated [res3].mkv")
            Path(fin_path).write_bytes(b"y")
            stub.state.default_script = [
                {"status": "downloading", "downloaded_bytes": 2048, "total_bytes": 8192, "speed": 700},
                {
                    "status": "finished",
                    "downloaded_bytes": 8192,
                    "total_bytes": 8192,
                    "speed": 0,
                    "path": fin_path,
                    "filename": "Delegated [res3].mkv",
                    "size": 8192,
                },
            ]
            out, t = _drive_add_task(
                downloads.AddTaskRequest(
                    url="https://www.youtube.com/watch?v=xyz", source="engine:ethos-download-engine"
                )
            )
            check(
                "resolve non-direct → delegated engine task",
                out.get("kind") == "engine" and bool(out.get("id")),
                str(out.get("kind")),
            )
            check(
                "the delegated task runs to completion",
                t.get("status") == "completed",
                f"{t.get('status')} {t.get('error')}",
            )
            check("the completed task points at the engine's file", t.get("path") == fin_path, str(t.get("path")))

            # D5: engine failure during resolve → 502.
            stub.state.default_script = None
            stub.state.resolve_status = 500
            try:
                _drive_add_task(
                    downloads.AddTaskRequest(url="https://example.com/page", source="engine:ethos-download-engine"),
                    wait_terminal=False,
                )
                check("engine failure during resolve → 502", False)
            except downloads.HTTPException as exc:
                check("engine failure during resolve → 502", exc.status_code == 502, str(exc.detail))
            stub.state.resolve_status = 200
        finally:
            downloads.ENGINE_POLL_INTERVAL = orig_interval

    failed = [name for name, ok, _d in results if not ok]
    if _OWN_DATA:
        shutil.rmtree(os.environ["ETHOS_DATA_DIR"], ignore_errors=True)
    shutil.rmtree(download_dir, ignore_errors=True)
    print(f"\n{'FAIL' if failed else 'OK'} — {len(failed)} failure(s)" + (f": {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
