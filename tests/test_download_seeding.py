"""Seeding ratio limits with auto-pause (#500 — ethos-packages#237 core half).

Finished local torrents keep seeding; Download Station parity needs per-task and
per-category ratio / seeding-time limits with an automatic action (pause/remove)
when exceeded. This test drives ``downloads._torrent_local_worker`` against a
stub torrent engine (same pattern as ``test_download_local_provider.py``):

- category schema: ``norm_categories`` keeps the optional seeding defaults,
  ``category_seeding`` resolves them, and a save/load roundtrip preserves them;
- inheritance: new tasks in a category pick the defaults up, explicit per-task
  values win (``_apply_seeding_limits``);
- enforcement: ratio exceedance → engine pause + task status ``paused``;
  seeding-time exceedance → same; ``seed_action=remove`` → engine cancel + the
  task record is dropped; no limits → the worker finalizes as before.
- API exposure: ``_public()`` carries uploaded bytes + current ratio.

Self-cleaning: state lives in a temp DATA_DIR removed at the end.
Run:  .venv/bin/python tests/test_download_seeding.py
"""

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
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-seed500-")
os.environ.setdefault("ETHOS_JWT_SECRET", "test-secret")

import backend.routers.downloads as downloads  # noqa: E402
import backend.services.download_config as download_config  # noqa: E402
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
        self.add_calls = []
        self.status_script = []  # list of /status download-entry lists; last repeats
        self.files_payload = {"gid": GID, "files": []}
        self.cancel_calls = []
        self.pause_calls = []


class _StubEngine(http.server.BaseHTTPRequestHandler):
    state: _StubState = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass

    def handle_error(self, request, client_address):  # noqa: N802, ARG002
        pass

    def _send(self, obj, status=200):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            self._send({"ok": True, "version": "1.1.0", "aria2": "1.37.0", "torrents": {}})
        elif path == "/status":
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
        length = int(self.headers.get("Content-Length") or 0)
        body = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length).decode() or "{}")
            except ValueError:
                body = {}
        path = urllib.parse.urlparse(self.path).path
        if path == "/add":
            self.state.add_calls.append(body)
            self._send({"gid": GID})
        elif path == "/cancel":
            self.state.cancel_calls.append(str(body.get("gid") or ""))
            self._send({})
        elif path == "/pause":
            self.state.pause_calls.append(str(body.get("gid") or ""))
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


def _local_task(target_dir: str, name: str = "Ubuntu.iso", task_id: str = "task_seed_1") -> dict:
    """A persisted-shaped local torrent task (as _make_debrid_task/pump hold it)."""
    return {
        "id": task_id,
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


def _active_entry(completed: int = 420, total: int = 1000) -> dict:
    return {
        "gid": GID,
        "status": "active",
        "progress": round(completed * 100.0 / total, 1) if total else 0.0,
        "completed_length": completed,
        "total_length": total,
        "download_speed": 100,
        "upload_length": 0,
        "error_message": "",
    }


def _complete_entry(total: int = 1000, uploaded: int = 0) -> dict:
    entry = _active_entry(completed=total, total=total)
    entry["status"] = "complete"
    entry["progress"] = 100.0
    entry["download_speed"] = 0
    entry["upload_length"] = uploaded
    return entry


def _files_payload(completed: int = 1000) -> dict:
    return {
        "gid": GID,
        "files": [
            {"index": 1, "path": "Ubuntu.iso", "length": 1000, "completed_length": completed, "selected": True},
        ],
    }


def main() -> int:
    download_dir = tempfile.mkdtemp(prefix="ethos-seed500-dl-")
    with path_scope.system_scope():
        download_config.save_config({"download_dir": download_dir, "debrid": {"provider": "local"}})

    # ── A. Category schema: seeding defaults survive normalization ──────────
    print("A. Category schema: per-category seeding defaults")
    raw = [
        {
            "name": "TV",
            "save_path": "",
            "max_ratio": 2.5,
            "max_seed_minutes": 4320,
            "seed_action": "remove",
        },
        {"name": "Movies", "save_path": "/srv/dl/movies", "max_ratio": "not-a-number", "seed_action": "explode"},
        {"name": "Plain", "save_path": ""},
    ]
    normed = download_config.norm_categories(raw)
    tv = next(c for c in normed if c["name"] == "TV")
    check(
        "norm_categories keeps max_ratio/max_seed_minutes/seed_action",
        tv.get("max_ratio") == 2.5 and tv.get("max_seed_minutes") == 4320 and tv.get("seed_action") == "remove",
        str(tv),
    )
    movies = next(c for c in normed if c["name"] == "Movies")
    check(
        "invalid seeding values are dropped",
        "max_ratio" not in movies and "seed_action" not in movies,
        str(movies),
    )
    plain = next(c for c in normed if c["name"] == "Plain")
    check("plain category stays untouched", "max_ratio" not in plain and "seed_action" not in plain, str(plain))

    cfg = {"categories": normed}
    check(
        "category_seeding resolves the defaults",
        download_config.category_seeding(cfg, "tv")
        == {"max_ratio": 2.5, "max_seed_minutes": 4320, "seed_action": "remove"},
    )
    check("category_seeding({}) for unknown name", download_config.category_seeding(cfg, "nope") == {})
    check("category_seeding({}) for blank name", download_config.category_seeding(cfg, "") == {})

    # Persistence roundtrip: the config API normalizes on save/load (#500).
    with path_scope.system_scope():
        download_config.save_config({"categories": normed})
        reloaded = download_config.load_config()
    tv2 = next((c for c in reloaded.get("categories") or [] if c.get("name") == "TV"), {})
    check(
        "seeding defaults survive the save/load roundtrip",
        tv2.get("max_ratio") == 2.5 and tv2.get("seed_action") == "remove",
        str(tv2),
    )

    # ── B. Inheritance onto new tasks ────────────────────────────────────────
    print("\nB. Category defaults inherit onto new tasks")
    task = _local_task(download_dir)
    downloads._apply_seeding_limits(task, cfg, "TV")
    check(
        "task inherits the category limits",
        task.get("max_ratio") == 2.5 and task.get("max_seed_minutes") == 4320 and task.get("seed_action") == "remove",
        str({k: task.get(k) for k in ("max_ratio", "max_seed_minutes", "seed_action")}),
    )
    task2 = _local_task(download_dir, task_id="task_seed_2")
    downloads._apply_seeding_limits(task2, cfg, "TV", {"max_ratio": 1.0})
    check(
        "explicit per-task value wins over the category default",
        task2.get("max_ratio") == 1.0 and task2.get("max_seed_minutes") == 4320,
        str(task2.get("max_ratio")),
    )
    task3 = _local_task(download_dir, task_id="task_seed_3")
    downloads._apply_seeding_limits(task3, cfg, "Plain")
    check(
        "no limits → no seeding fields (finalize as completed)",
        "max_ratio" not in task3 and "max_seed_minutes" not in task3 and "seed_action" not in task3,
        str(task3),
    )

    orig_interval = downloads.TORRENT_POLL_INTERVAL
    downloads.TORRENT_POLL_INTERVAL = 0.05
    try:
        with _StubbedEngine() as stub:
            # ── C. Ratio exceedance → auto-pause (AC1) ──────────────────────
            print("\nC. Worker: ratio limit exceeded → paused")
            stub.state.status_script = [[_active_entry(420)], [_complete_entry(1000, uploaded=2000)]]
            stub.state.files_payload = _files_payload(1000)
            task = _local_task(download_dir)
            task["max_ratio"] = 1.5  # uploaded 2000 / downloaded 1000 = 2.0 ≥ 1.5
            stop = threading.Event()
            with path_scope.system_scope():
                downloads._torrent_local_worker(task, stop)
            check("engine download paused", stub.state.pause_calls == [GID], str(stub.state.pause_calls))
            check("task status is paused", task["status"] == "paused", task["status"])
            check(
                "uploaded bytes tracked on the task",
                int(task.get("_uploaded") or 0) == 2000,
                str(task.get("_uploaded")),
            )

            # ── D. Seeding-time exceedance → auto-pause ─────────────────────
            print("\nD. Worker: seeding-time limit exceeded → paused")
            stub.state.pause_calls.clear()
            stub.state.status_script = [[_active_entry(420)], [_complete_entry(1000, uploaded=0)]]
            task = _local_task(download_dir, task_id="task_seed_4")
            task["max_seed_minutes"] = 1
            task["_seed_started_at"] = time.time() - 120  # 2 minutes already seeded
            with path_scope.system_scope():
                downloads._torrent_local_worker(task, threading.Event())
            check("time-limit pause reached the engine", stub.state.pause_calls == [GID], str(stub.state.pause_calls))
            check("task status is paused (time limit)", task["status"] == "paused", task["status"])

            # ── E. seed_action=remove → engine cancel + task dropped ────────
            print("\nE. Worker: seed_action=remove cancels and drops the task")
            stub.state.cancel_calls.clear()
            stub.state.status_script = [[_complete_entry(1000, uploaded=900)]]
            task = _local_task(download_dir, task_id="task_seed_5")
            task["max_ratio"] = 0.5  # 900/1000 = 0.9 ≥ 0.5
            task["seed_action"] = "remove"
            downloads._tasks.append(task)
            try:
                with path_scope.system_scope():
                    downloads._torrent_local_worker(task, threading.Event())
                check("engine cancel reached", stub.state.cancel_calls == [GID], str(stub.state.cancel_calls))
                check("task record removed", task not in downloads._tasks)
            finally:
                if task in downloads._tasks:
                    downloads._tasks.remove(task)

            # ── F. No limits → finalize as before (regression) ──────────────
            print("\nF. Worker without limits finalizes as completed")
            stub.state.pause_calls.clear()
            stub.state.cancel_calls.clear()
            stub.state.status_script = [[_active_entry(420)], [_complete_entry(1000, uploaded=50)]]
            task = _local_task(download_dir, task_id="task_seed_6")
            with path_scope.system_scope():
                downloads._torrent_local_worker(task, threading.Event())
            check("no pause/cancel without limits", not stub.state.pause_calls and not stub.state.cancel_calls)
            check(
                "worker left the final status to the caller",
                task["status"] == "waiting" and task["_debrid_progress"] == 100,
                f"{task['status']} {task['_debrid_progress']}",
            )

            # ── G. /api/downloads/tasks exposure ────────────────────────────
            print("\nG. _public exposes uploaded bytes + ratio")
            task = _local_task(download_dir, task_id="task_seed_7")
            task["status"] = "paused"
            task["_uploaded"] = 500
            task["downloaded"] = 1000
            task["max_ratio"] = 2.0
            pub = downloads._public(task)
            check("uploaded exposed", pub.get("uploaded") == 500, str(pub.get("uploaded")))
            check("ratio exposed", pub.get("ratio") == 0.5, str(pub.get("ratio")))
            check("limits exposed", pub.get("max_ratio") == 2.0 and pub.get("seed_action") == "", str(pub))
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
