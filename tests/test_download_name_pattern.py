#!/usr/bin/env python3
"""Downloads name-pattern organization (#502) — end-to-end regression.

Boots its own isolated instance (throwaway port + ETHOS_DATA_DIR + test JWT
secret, same pattern as tests/test_downloads.py) and verifies:
  * a category ``name_pattern`` renames the completed task's file inside the
    destination directory (AC1),
  * invalid/out-of-scope patterns are rejected by POST /config with a clear
    400 message (AC2),
  * changing ``name_pattern`` afterwards does NOT touch already-completed
    tasks (AC3 — the rename happens exactly once, at completion).

Run:  .venv/bin/python tests/test_download_name_pattern.py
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
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from test_download_ftp import FtpFixtureServer  # noqa: E402

SECRET = "***"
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
                "username": f"np-{role}",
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
            status, _body, _h = _call(base, "GET", "/api/system/status")
        except OSError:
            status = 0
        if status == 401:
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ethos-npat-test-"))
    download_dir = Path(tempfile.mkdtemp(prefix="ethos-npat-target-"))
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
    try:
        if not _wait_ready(base, proc):
            print("Instance failed to start. Log tail:")
            print(log_path.read_text()[-3000:])
            return 1

        print("name_pattern config (AC2 — validation)")
        status, body, _h = _call(
            base,
            "POST",
            "/api/downloads/config",
            admin,
            {"categories": [{"name": "movies", "save_path": str(download_dir), "name_pattern": "{name}_dl.{ext}"}]},
        )
        cats = (body or {}).get("categories") if isinstance(body, dict) else None
        check("config with a valid name_pattern saves", status == 200, f"HTTP {status}: {str(body)[:160]}")
        check(
            "saved category carries the name_pattern",
            bool(cats) and cats[0].get("name_pattern") == "{name}_dl.{ext}",
            str(cats),
        )
        for bad, why in (("a/b", "separator"), ("../x", "dotdot"), ("{evil}", "unknown placeholder")):
            status, body, _h = _call(
                base,
                "POST",
                "/api/downloads/config",
                admin,
                {"categories": [{"name": "movies", "save_path": str(download_dir), "name_pattern": bad}]},
            )
            detail = (body or {}).get("detail") if isinstance(body, dict) else ""
            check(
                f"invalid name_pattern ({why}) → 400 with a clear message",
                status == 400 and bool(detail),
                f"HTTP {status}: {str(body)[:160]}",
            )

        print("\ncompletion rename (AC1)")
        payload = os.urandom(200_000)
        fixture = FtpFixtureServer({"/ftp-payload.bin": payload})
        ftp_url = f"ftp://127.0.0.1:{fixture.port}/ftp-payload.bin"
        status, created, _h = _call(base, "POST", "/api/downloads/tasks", admin, {"url": ftp_url, "category": "movies"})
        task_id = (created or {}).get("id") if isinstance(created, dict) else None
        check("task created in the category", status == 200 and bool(task_id), f"HTTP {status}: {str(created)[:160]}")
        state = None
        deadline = time.time() + 25
        while task_id and time.time() < deadline:
            _s, state, _h = _call(base, "GET", f"/api/downloads/tasks/{task_id}", admin)
            if isinstance(state, dict) and state.get("status") in ("completed", "error"):
                break
            time.sleep(0.2)
        check(
            "download completes",
            isinstance(state, dict) and state.get("status") == "completed",
            str((state or {}).get("error") or (state or {}).get("status")),
        )
        renamed = download_dir / "ftp-payload_dl.bin"
        original = download_dir / "ftp-payload.bin"
        check(
            "completed file is renamed per the pattern inside the dest dir",
            renamed.is_file() and renamed.stat().st_size == len(payload),
            str(sorted(os.listdir(download_dir))),
        )
        check("original name no longer exists", not original.exists(), str(original))
        check(
            "task path points at the renamed file",
            isinstance(state, dict) and os.path.basename(str(state.get("path") or "")) == "ftp-payload_dl.bin",
            str((state or {}).get("path")),
        )

        print("\nregression (AC3 — later pattern changes never re-apply)")
        status, _body, _h = _call(
            base,
            "POST",
            "/api/downloads/config",
            admin,
            {"categories": [{"name": "movies", "save_path": str(download_dir), "name_pattern": "{name}_v2.{ext}"}]},
        )
        check("pattern change saves", status == 200, f"HTTP {status}")
        time.sleep(1.5)  # give any (wrong) re-application a chance to happen
        check(
            "already-completed task is NOT renamed again",
            not (download_dir / "ftp-payload_v2.bin").exists() and renamed.is_file(),
            str(sorted(os.listdir(download_dir))),
        )
        _s, state2, _h = _call(base, "GET", f"/api/downloads/tasks/{task_id}", admin)
        check(
            "task path unchanged after the pattern change",
            isinstance(state2, dict) and os.path.basename(str(state2.get("path") or "")) == "ftp-payload_dl.bin",
            str((state2 or {}).get("path")),
        )
        if task_id:
            _call(base, "DELETE", f"/api/downloads/tasks/{task_id}?delete_file=true", admin)
        fixture.stop()
    finally:
        log.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(data_dir, ignore_errors=True)
        shutil.rmtree(download_dir, ignore_errors=True)

    failed = [name for name, ok, _d in _results if not ok]
    print(f"\n{'FAIL' if failed else 'OK'} — {len(failed)} failure(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
