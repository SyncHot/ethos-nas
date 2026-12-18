"""Local torrent provider slot (#169) — registry, loopback client, router.

The `local` provider routes magnet/.torrent downloads to the
``ethos-torrent-engine`` package (aria2c over loopback) instead of a debrid
account. No server and no real aria2: a stub engine HTTP server on a free port
stands in for the package and ``package_client``'s availability/port lookups
are pointed at it (same pattern as ``test_download_engine_routing.py``).

Covers:
- registry: `local` spec (kind=engine, CAP_TORRENTS, no credentials),
  credential-less completeness, slot resolution;
- loopback client: add/status/files/pause/resume/cancel, missing package →
  TorrentEngineMissing, engine 500 → TorrentEngineError;
- worker: add once → poll /status + /files → progress mapped on the task,
  complete → files done, error state → RuntimeError, stop → engine pause;
- router end-to-end: POST /tasks magnet with debrid.provider=local runs the
  worker to completion; cancel calls the engine /cancel; missing package →
  503 install hint; GET /providers lists the new provider.

Self-cleaning: state lives in a temp DATA_DIR removed at the end.
Run:  .venv/bin/python tests/test_download_local_provider.py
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
import types
import urllib.parse
from pathlib import Path
from typing import cast

from fastapi import Request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Isolate state before any backend import resolves settings.DATA_DIR.
_OWN_DATA = not os.environ.get("ETHOS_DATA_DIR")
if _OWN_DATA:
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-local169-")
os.environ.setdefault("ETHOS_JWT_SECRET", "test-secret")

import backend.routers.downloads as downloads  # noqa: E402
import backend.services.download_config as download_config  # noqa: E402
import backend.services.download_providers as providers  # noqa: E402
import backend.services.download_torrent_client as torrent_engine  # noqa: E402
from backend.services import package_client, path_scope  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Ubuntu.iso"
GID = "***"


# ── stub torrent engine (stands in for the ethos-torrent-engine package) ─────
class _StubState:
    def __init__(self):
        self.add_calls = []  # every /add payload
        self.add_response = {"gid": GID}
        self.add_status = 200  # non-200 → {"error": …} like the engine
        self.add_error = "bad magnet"
        self.status_script = []  # list of /status download-entry lists; last repeats
        self.status_500: str | None = None  # when set, /status answers this HTTP error
        self.files_payload = {"gid": GID, "files": []}
        self.cancel_calls = []
        self.pause_calls = []
        self.resume_calls = []
        self.delay = 0.0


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

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode() or "{}")
        except ValueError:
            return {}

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/health":
            self._send(
                {
                    "ok": True,
                    "version": "1.0.0",
                    "aria2": "1.37.0",
                    "torrents": {"active": 0, "waiting": 0, "stopped": 0},
                }
            )
        elif path == "/status":
            if self.state.status_500:
                self._send({"error": self.state.status_500}, status=500)
                return
            script = self.state.status_script
            entries = script[-1] if script else []
            if len(script) > 1:
                entries = script.pop(0)
            self._send({"downloads": entries, "global": {"download_speed": 0}})
        elif path == "/files":
            self._send(self.state.files_payload)
        else:
            self._send({"error": "not found"}, status=404)

    def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_body()
        if path == "/add":
            self.state.add_calls.append(body)
            if self.state.add_status != 200:
                self._send({"error": self.state.add_error}, status=self.state.add_status)
                return
            self._send(self.state.add_response)
        elif path == "/cancel":
            self.state.cancel_calls.append(str(body.get("gid") or ""))
            self._send({})
        elif path == "/pause":
            self.state.pause_calls.append(str(body.get("gid") or ""))
            self._send({})
        elif path == "/resume":
            self.state.resume_calls.append(str(body.get("gid") or ""))
            self._send({})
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


def _local_task(target_dir: str, name: str = "Ubuntu.iso") -> dict:
    """A persisted-shaped local torrent task (as _make_debrid_task/pump hold it)."""
    return {
        "id": "task_local_1",
        "url": MAGNET,
        "name": name,
        "path": os.path.join(target_dir, name),
        "kind": "debrid",
        "owner": "system",
        "source": "auto",
        "provider": "local",
        "_debrid_key": "",
        "_debrid_id": 0,
        "_torrent_gid": "",
        "_debrid_status": "",
        "_debrid_progress": 0,
        "_files": [],
        "status": "waiting",
        "size": 0,
        "downloaded": 0,
        "speed": 0,
        "error": "",
        "category": "",
        "created_at": 1.0,
        "started_at": 0,
        "finished_at": 0,
    }


def _active_entry(completed: int = 420, total: int = 1000, speed: int = 100) -> dict:
    return {
        "gid": GID,
        "status": "active",
        "progress": round(completed * 100.0 / total, 1) if total else 0.0,
        "completed_length": completed,
        "total_length": total,
        "download_speed": speed,
        "error_message": "",
    }


def _complete_entry(total: int = 1000) -> dict:
    entry = _active_entry(completed=total, total=total, speed=0)
    entry["status"] = "complete"
    entry["progress"] = 100.0
    return entry


def _files_payload(completed: int = 1000) -> dict:
    return {
        "gid": GID,
        "files": [
            {"index": 1, "path": "Ubuntu.iso", "length": 1000, "completed_length": completed, "selected": True},
        ],
    }


def main() -> int:
    download_dir = tempfile.mkdtemp(prefix="ethos-local169-dl-")
    with path_scope.system_scope():
        download_config.save_config({"download_dir": download_dir, "debrid": {"provider": "local"}})

    # ── A. Registry decisions (pure) ────────────────────────────────────────
    print("A. Registry: the local slot (pure)")
    spec = providers.get("local")
    check("local is registered", spec is not None)
    check("local is an engine provider", spec is not None and spec.kind == "engine")
    check(
        "local claims torrents only",
        spec is not None
        and spec.capabilities == frozenset({providers.CAP_TORRENTS})
        and providers.eligible_slots("local") == ["torrent"],
    )
    check("local declares no credentials", spec is not None and not spec.credentials)
    check("credential-less engine provider is complete", providers.credentials_complete("local", {}))
    check("debrid providers still need their key", not providers.credentials_complete("realdebrid", {}))
    check(
        "needs_secret distinguishes them", not providers.needs_secret("local") and providers.needs_secret("realdebrid")
    )
    chosen, creds = providers.select_torrent_provider({"debrid": {"provider": "local"}})
    check("torrent slot resolves to local without credentials", chosen == "local" and creds == {})
    check("parse_source accepts local", providers.parse_source("local") == "local")
    check("local is a torrent provider", providers.is_torrent_provider("local"))

    with _StubbedEngine() as stub:
        # ── B. Loopback client against the stub engine ──────────────────────
        print("\nB. Loopback client (stub engine)")
        check("is_installed sees the stub", torrent_engine.is_installed())
        res = torrent_engine.add(uri=MAGNET, directory=download_dir, out="Ubuntu.iso")
        check("add returns the engine gid", res.get("gid") == GID)
        call = stub.state.add_calls[-1]
        check(
            "add forwards uri/dir/out",
            call.get("uri") == MAGNET and call.get("dir") == download_dir and call.get("out") == "Ubuntu.iso",
            str(call),
        )
        try:
            torrent_engine.add(directory=download_dir)
            check("add without uri/torrent_b64 → TorrentEngineError", False)
        except torrent_engine.TorrentEngineError:
            check("add without uri/torrent_b64 → TorrentEngineError", True)

        stub.state.status_script = [[_active_entry()]]
        snap = torrent_engine.status(GID)
        check("status returns the snapshot", isinstance(snap.get("downloads"), list))
        stub.state.files_payload = _files_payload(420)
        flist = torrent_engine.files(GID)
        check("files returns the per-file list", len(flist) == 1 and flist[0]["index"] == 1)
        torrent_engine.pause(GID)
        torrent_engine.resume(GID)
        torrent_engine.cancel(GID)
        check(
            "pause/resume/cancel reach the engine",
            stub.state.pause_calls == [GID] and stub.state.resume_calls == [GID] and stub.state.cancel_calls == [GID],
        )

        # Package not installed → TorrentEngineMissing (the 503 install-hint source).
        package_client.is_available = lambda pkg_id: False
        try:
            torrent_engine.status(GID)
            check("package missing → TorrentEngineMissing", False)
        except torrent_engine.TorrentEngineMissing:
            check("package missing → TorrentEngineMissing", True)
        package_client.is_available = lambda pkg_id: True

        # Engine 500 → TorrentEngineError with the engine's detail.
        stub.state.status_500 = "aria2 exploded"
        try:
            torrent_engine.status(GID)
            check("engine 500 → TorrentEngineError with detail", False)
        except torrent_engine.TorrentEngineError as exc:
            check("engine 500 → TorrentEngineError with detail", "aria2 exploded" in str(exc), str(exc))
        stub.state.status_500 = None

        # verify() probes the package instead of credentials.
        check("verify(local) probes the engine", providers.verify("local", {}).get("ok") is True)

        # ── C. Worker (direct drive, no retry loop) ─────────────────────────
        print("\nC. Local torrent worker (/status + /files polling)")
        orig_interval = downloads.TORRENT_POLL_INTERVAL
        downloads.TORRENT_POLL_INTERVAL = 0.05
        try:
            stub.state.add_calls.clear()
            stub.state.status_script = [
                [_active_entry(420)],
                [_active_entry(800)],
                [_complete_entry()],
            ]
            stub.state.files_payload = _files_payload(1000)
            task = _local_task(download_dir)
            stop = threading.Event()
            with path_scope.system_scope():
                downloads._torrent_local_worker(task, stop)
            check("worker added the magnet once", len(stub.state.add_calls) == 1, str(stub.state.add_calls))
            check("gid persisted on the task", task.get("_torrent_gid") == GID)
            check(
                "progress mapped from /status",
                task["downloaded"] == 1000
                and task["size"] == 1000
                and task["_debrid_progress"] == 100
                and task["speed"] == 0,
                f"{task['downloaded']}/{task['size']} {task['_debrid_progress']}%",
            )
            check(
                "files mapped from /files",
                len(task.get("_files") or []) == 1
                and task["_files"][0]["name"] == "Ubuntu.iso"
                and task["_files"][0]["downloaded"] is True,
                str(task.get("_files")),
            )

            # Error state → RuntimeError carrying the engine's message.
            stub.state.status_script = [
                [
                    {
                        "gid": GID,
                        "status": "error",
                        "progress": 10.0,
                        "completed_length": 100,
                        "total_length": 1000,
                        "download_speed": 0,
                        "error_message": "tracker died",
                    }
                ],
            ]
            task_err = _local_task(download_dir)
            task_err["id"] = "task_local_2"
            task_err["_torrent_gid"] = GID  # already added — worker must not re-add
            stub.state.add_calls.clear()
            try:
                with path_scope.system_scope():
                    downloads._torrent_local_worker(task_err, threading.Event())
                check("engine error → RuntimeError", False)
            except RuntimeError as exc:
                check("engine error → RuntimeError", "tracker died" in str(exc), str(exc))
            check("error worker does not re-add", not stub.state.add_calls)

            # stop_event → best-effort engine pause, no exception.
            stub.state.status_script = [[_active_entry()]]
            task_pause = _local_task(download_dir)
            task_pause["id"] = "task_local_3"
            task_pause["_torrent_gid"] = GID
            stop_paused = threading.Event()
            stop_paused.set()
            stub.state.pause_calls.clear()
            with path_scope.system_scope():
                downloads._torrent_local_worker(task_pause, stop_paused)
            check("stop_event pauses the engine download", stub.state.pause_calls == [GID], str(stub.state.pause_calls))

            # ── D. Router end-to-end ────────────────────────────────────────
            print("\nD. Router: POST /tasks magnet → local engine")

            async def _run_add_wait(payload, terminal=True) -> tuple[dict, dict]:
                """add_task on a fresh loop; wait inside the scope (like #170).

                Returns ``(public_task, final_task)`` — ``final_task`` is ``{}``
                when ``terminal=False`` (the caller only checks creation).
                """
                out: dict = {}
                final: dict = {}
                with path_scope.system_scope():
                    out = await downloads.add_task(payload)
                    if terminal:
                        deadline = time.time() + 25.0
                        while time.time() < deadline:
                            t = downloads._find(out["id"])
                            if t and t.get("status") in ("completed", "error", "canceled"):
                                final = dict(t)
                                break
                            await asyncio.sleep(0.1)
                        else:
                            final = dict(downloads._find(out["id"]) or {})
                return out, final

            stub.state.add_calls.clear()
            stub.state.status_script = [[_active_entry(420)], [_complete_entry()]]
            stub.state.files_payload = _files_payload(1000)
            out, final = asyncio.run(_run_add_wait(downloads.AddTaskRequest(url=MAGNET, name="Ubuntu.iso")))
            check("task created with provider=local", out.get("provider") == "local", str(out.get("provider")))
            check(
                "task completed via the engine",
                final.get("status") == "completed",
                f"{final.get('status')} {final.get('error')}",
            )
            check(
                "engine received the magnet",
                len(stub.state.add_calls) == 1 and stub.state.add_calls[0].get("uri") == MAGNET,
                str(stub.state.add_calls),
            )

            # Cancel → the engine /cancel is called for the task's gid.
            stub.state.status_script = [[_active_entry(100)]]
            stub.state.cancel_calls.clear()

            async def _run_add_cancel() -> tuple[dict, list]:
                out2: dict = {}
                calls: list = []
                with path_scope.system_scope():
                    payload = downloads.AddTaskRequest(
                        url="magnet:?xt=urn:btih:abcdefabcdefabcdefabcdefabcdefabcdefabcd&dn=Second.iso",
                        name="Second.iso",
                    )
                    out2 = await downloads.add_task(payload)
                    deadline = time.time() + 25.0
                    while time.time() < deadline:
                        t2 = downloads._find(out2["id"])
                        if t2 and t2.get("_torrent_gid"):
                            break
                        await asyncio.sleep(0.1)
                    await downloads.cancel_task(out2["id"])
                    calls = list(stub.state.cancel_calls)
                return out2, calls

            _out2, cancel_calls = asyncio.run(_run_add_cancel())
            check("cancel calls the engine /cancel", GID in cancel_calls, str(cancel_calls))

            # Missing package → 503 with the install hint.
            package_client.is_available = lambda pkg_id: False
            try:
                asyncio.run(_run_add_wait(downloads.AddTaskRequest(url=MAGNET, name="Ubuntu.iso"), terminal=False))
                check("missing package → HTTPException 503", False)
            except downloads.HTTPException as exc:
                check("missing package → HTTPException 503", exc.status_code == 503, str(exc.status_code))
                check("503 detail hints at Packages", "Packages" in str(exc.detail), str(exc.detail))
            finally:
                package_client.is_available = lambda pkg_id: True

            # ── E. /providers catalogue ─────────────────────────────────────
            print("\nE. GET /providers lists the local slot")

            async def _providers_catalogue() -> dict:
                request = cast(
                    "Request",
                    types.SimpleNamespace(
                        state=types.SimpleNamespace(current_user={"username": "admin", "role": "admin"})
                    ),
                )
                body: dict = {}
                with path_scope.system_scope():
                    body = await downloads.list_providers(request)
                return body

            body = asyncio.run(_providers_catalogue()) or {}
            by_id = {p.get("id"): p for p in body.get("providers") or []}
            local_item = by_id.get("local") or {}
            check("/providers includes local", bool(local_item))
            check(
                "local is kind=engine without credentials",
                local_item.get("kind") == "engine" and local_item.get("credentials") == [],
            )
            check("torrent slot lists local", "local" in ((body.get("slots") or {}).get("torrent") or []))
            check(
                "active torrent slot is local",
                (body.get("active") or {}).get("torrent") == "local",
                str(body.get("active")),
            )
        finally:
            downloads.TORRENT_POLL_INTERVAL = orig_interval

    # ── Summary ──────────────────────────────────────────────────────────────
    failed = [name for name, ok, _detail in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
    shutil.rmtree(download_dir, ignore_errors=True)
    if _OWN_DATA:
        shutil.rmtree(os.environ["ETHOS_DATA_DIR"], ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
