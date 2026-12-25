#!/usr/bin/env python3
"""Remote job add — POST /api/downloads/jobs (ethos-packages#236 parity slice).

Boots its own isolated instance (throwaway port + ETHOS_DATA_DIR + test JWT
secret) so it can mint admin/user tokens without a PAM login and never touches
production state.

Covers:
  * missing / wrong token → 401 and no task is created
  * POST with a token adds the job(s) and returns their ids
  * the same URL added twice does not duplicate the queue (duplicate flag,
    both across requests and within one batch)
  * a rejected URL fails only its own entry, not the whole batch
  * non-admin users may use the endpoint (no require_admin)

Run:  .venv/bin/python tests/test_download_remote_jobs.py
"""

import base64
import hashlib
import hmac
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
sys.path.insert(0, str(ROOT))

SECRET = "remote-jobs-test-secret"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": f"rj-{role}",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base: str, method: str, path: str, token: str | None = None, body=None) -> tuple[int, object, dict]:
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
            status, _body, _h = _call(base, "GET", "/api/system/status")
        except OSError:
            status = 0
        if status == 401:
            return True
        time.sleep(0.3)
    return False


def _task_ids(base: str, token: str) -> list[str]:
    status, body, _h = _call(base, "GET", "/api/downloads/tasks", token)
    if status != 200 or not isinstance(body, dict):
        return []
    return [str(t.get("id")) for t in body.get("tasks", [])]


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ethos-remote-jobs-test-"))
    download_dir = Path(tempfile.mkdtemp(prefix="ethos-rj-target-"))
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
    admin = _token("admin")
    user = _token("user")

    try:
        if not _wait_ready(base, proc):
            print("Instance failed to start. Log tail:")
            print(log_path.read_text()[-3000:])
            return 1

        # Point the download dir at a throwaway folder so tasks never touch real state.
        cfg_status, _cb, _ch = _call(base, "POST", "/api/downloads/config", admin, {"download_dir": str(download_dir)})
        check("admin can set download_dir", cfg_status == 200, f"HTTP {cfg_status}")

        print("Auth (AC: brak/zły token → 401, zero zadań)")
        before = _task_ids(base, admin)
        status, _b, _h = _call(base, "POST", "/api/downloads/jobs", None, {"urls": "https://example.com/no-auth.bin"})
        check("no token → 401", status == 401, f"got {status}")
        check(
            "wrong token → 401",
            _call(base, "POST", "/api/downloads/jobs", "garbage-token", {"urls": "https://example.com/bad.bin"})[0]
            == 401,
        )
        after = _task_ids(base, admin)
        check("rejected requests created no task", before == after, f"{before} -> {after}")

        print("Add with token (AC: zwraca id zadania)")
        url_a = "https://example.com/remote-job-a.bin"
        status, body, _h = _call(base, "POST", "/api/downloads/jobs", admin, {"urls": url_a})
        ok = status == 200 and isinstance(body, dict) and body.get("added") == 1
        job = (body or {}).get("jobs", [{}])[0] if isinstance(body, dict) else {}
        check("POST with token → 200, added=1", ok, f"status={status} body={body}")
        check("response carries the task id", bool(job.get("id")) and not job.get("duplicate"), str(job))
        task_id = str(job.get("id") or "")
        check("task visible in GET /tasks", bool(task_id) and task_id in _task_ids(base, admin))

        print("Dedup (AC: ten sam URL 2x → brak duplikatu)")
        status, body2, _h = _call(base, "POST", "/api/downloads/jobs", admin, {"urls": url_a})
        job2 = (body2 or {}).get("jobs", [{}])[0] if isinstance(body2, dict) else {}
        check("second add → duplicate flag", status == 200 and job2.get("duplicate") is True, str(job2))
        check("duplicate reports the existing id", str(job2.get("id") or "") == task_id, str(job2))
        check("queue still has one task for the URL", _task_ids(base, admin).count(task_id) == 1)

        url_b = "https://example.com/remote-job-b.bin"
        status, body3, _h = _call(base, "POST", "/api/downloads/jobs", admin, {"urls": [url_a, url_b]})
        jobs3 = (body3 or {}).get("jobs", []) if isinstance(body3, dict) else []
        check(
            "in-batch duplicate flagged",
            status == 200 and len(jobs3) == 2 and jobs3[0].get("duplicate") is True,
            str(jobs3),
        )
        check(
            "in-batch new URL added",
            status == 200 and len(jobs3) == 2 and bool(jobs3[1].get("id")) and not jobs3[1].get("duplicate"),
            str(jobs3),
        )

        print("Authz")
        # Non-admin accounts reach the endpoint (no require_admin); their own
        # per-user download slice may reject the folder, which is add_task's job.
        status_u, _bu, _hu = _call(base, "POST", "/api/downloads/jobs", user, {"urls": url_b})
        check("non-admin reaches the endpoint (not admin-gated)", status_u == 200, f"HTTP {status_u}")

        print("Batch error isolation")
        status, body4, _h = _call(
            base, "POST", "/api/downloads/jobs", admin, {"urls": ["gopher://example.com/x", url_b]}
        )
        jobs4 = (body4 or {}).get("jobs", []) if isinstance(body4, dict) else []
        check(
            "bad URL fails only its entry",
            len(jobs4) == 2 and bool(jobs4[0].get("error")) and bool(jobs4[1].get("duplicate")),
            str(jobs4),
        )
        b4 = body4 if isinstance(body4, dict) else {}
        check("summary counts failed/duplicate", b4.get("failed") == 1 and b4.get("duplicates") == 1, str(body4))

        print("Validation")
        check("empty urls → 400", _call(base, "POST", "/api/downloads/jobs", admin, {"urls": []})[0] == 400)
        check(
            "unknown field → 422",
            _call(base, "POST", "/api/downloads/jobs", admin, {"urls": url_a, "oops": 1})[0] == 422,
        )

        failed = [r for r in _results if not r[1]]
        print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
        return 1 if failed else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        shutil.rmtree(data_dir, ignore_errors=True)
        shutil.rmtree(download_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
