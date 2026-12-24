#!/usr/bin/env python3
"""Central task registry (issue #454) — API E2E on an isolated instance.

Boots its own uvicorn on a free port with a temp ETHOS_DATA_DIR, mints an
admin JWT, then exercises: authorization, GET /api/tasks shape (next_run /
last_result / duration), the enable/disable toggle and its persistence across
a process restart (the AC3 guarantee).

Run: .venv/bin/python tests/test_tasks_api.py
"""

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

DATA = tempfile.mkdtemp(prefix="ethos-tasks-api-data-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "***",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(base: str, method: str, path: str, token: str = "", body=None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload or b"{}")
        except json.JSONDecodeError:
            return exc.code, {"detail": payload.decode(errors="replace")}


def wait_ready(base: str) -> bool:
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def spawn_server(port: int):
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def main() -> int:
    source = tempfile.mkdtemp(prefix="tasks-api-src-")
    destination = tempfile.mkdtemp(prefix="tasks-api-dst-")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    admin = _create_token("admin", "admin", "admin")
    user = _create_token("user", "user", "user")

    proc = spawn_server(port)
    try:
        if not wait_ready(base):
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            return 1

        print("\n[1] authorization")
        status, _ = request(base, "GET", "/api/tasks")
        check("unauthenticated request is 401", status == 401, f"HTTP {status}")
        status, _ = request(base, "GET", "/api/tasks", user)
        check("non-admin request is 403", status == 403, f"HTTP {status}")

        print("\n[2] seed a backup schedule")
        status, created = request(
            base,
            "POST",
            "/api/backup/schedules",
            admin,
            {
                "name": "Registry test",
                "type": "folder",
                "source": source,
                "destination": destination,
                "cron": "0 4 1 1 *",
            },
        )
        check("schedule created", status == 201, f"HTTP {status} {created}")
        schedule_id = (created.get("schedule") or {}).get("id") or ""

        print("\n[3] GET /api/tasks shape")
        status, listing = request(base, "GET", "/api/tasks", admin)
        check("list returns 200", status == 200, f"HTTP {status}")
        tasks = listing.get("tasks") or []
        task = next((item for item in tasks if item.get("id") == f"backup:{schedule_id}"), None)
        check("backup schedule listed with backup:<id>", task is not None, str(tasks)[:300])
        if task:
            required = {
                "id",
                "name",
                "source",
                "enabled",
                "schedule",
                "next_run",
                "last_result",
                "last_run_at",
                "duration_s",
                "detail",
            }
            check("every registry field present", required.issubset(task.keys()), str(sorted(task)))
            check("task enabled by default", task.get("enabled") is True)
            check("next_run computed for a valid cron", bool(task.get("next_run")), str(task.get("next_run")))
            # A fresh schedule carries last_status="never" (backup router seeds it).
            check(
                "last_result unset before first run",
                task.get("last_result") in (None, "never"),
                str(task.get("last_result")),
            )
            check("duration None before first run", task.get("duration_s") is None)

        print("\n[4] toggle enable/disable")
        status, toggled = request(base, "PUT", f"/api/tasks/backup:{schedule_id}", admin, {"enabled": False})
        check("toggle returns 200", status == 200, f"HTTP {status} {toggled}")
        check("response reports disabled", (toggled.get("task") or {}).get("enabled") is False)
        status, listing = request(base, "GET", "/api/tasks", admin)
        task = next((item for item in (listing.get("tasks") or []) if item.get("id") == f"backup:{schedule_id}"), None)
        check("disabled state visible in the list", task is not None and task.get("enabled") is False)

        print("\n[5] invalid ids")
        status, _ = request(base, "PUT", "/api/tasks/backup:nope", admin, {"enabled": True})
        check("unknown backup id is 404", status == 404, f"HTTP {status}")
        status, _ = request(base, "PUT", "/api/tasks/cron:nope", admin, {"enabled": True})
        check("unknown cron id is 404", status == 404, f"HTTP {status}")
        status, _ = request(base, "PUT", "/api/tasks/garbage", admin, {"enabled": True})
        check("malformed task id is 400", status == 400, f"HTTP {status}")

        print("\n[6] persistence across a process restart (AC3)")
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        port2 = free_port()
        base2 = f"http://127.0.0.1:{port2}"
        proc = spawn_server(port2)
        if not wait_ready(base2):
            check("server restarts", False, (proc.stderr.read() if proc.stderr else "")[-500:])
        else:
            status, listing = request(base2, "GET", "/api/tasks", admin)
            task = next(
                (item for item in (listing.get("tasks") or []) if item.get("id") == f"backup:{schedule_id}"), None
            )
            check("toggle survived the restart", task is not None and task.get("enabled") is False, str(task))

        print("\n[7] cron records at the service level (no crontab writes)")
        from backend.services import scheduled_tasks  # noqa: E402

        jobs = [
            {
                "id": "deadbeef-0000",
                "schedule": "0 3 * * *",
                "command": "/bin/true",
                "comment": "Registry fixture",
                "enabled": True,
            }
        ]
        cron_records = scheduled_tasks.cron_tasks(jobs)
        check(
            "cron job mapped into the registry",
            len(cron_records) == 1 and cron_records[0]["id"] == "cron:deadbeef-0000",
            str(cron_records),
        )
        if cron_records:
            record = cron_records[0]
            check("cron next_run computed", bool(record["next_run"]), str(record))
            check(
                "disabled cron job has no next_run",
                scheduled_tasks.cron_tasks([{**jobs[0], "enabled": False}])[0]["next_run"] is None,
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    shutil.rmtree(DATA, ignore_errors=True)
    shutil.rmtree(source, ignore_errors=True)
    shutil.rmtree(destination, ignore_errors=True)

    print(f"\n{len(FAILURES)} failure(s)" + (f": {FAILURES}" if FAILURES else ""))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
