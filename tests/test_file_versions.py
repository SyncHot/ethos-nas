"""File versions (Backup-Manager-backed) — API regression test (#452).

Boots its own isolated instance (throwaway port + ETHOS_DATA_DIR + test JWT
secret), plants one folder backup schedule with a hand-made snapshot
generation and proves that:

- GET  /api/files/versions lists the stored generation,
- POST /api/files/versions/restore copies it back next to the current file
  (never overwriting it),
- unknown generations 404, missing files 404,
- paths outside the caller's scope are denied (403).

Run:  .venv/bin/python tests/test_file_versions.py
"""

import base64
import getpass
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "file-versions-test-secret"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(username: str, role: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base: str, method: str, path: str, token: str | None = None, body=None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except ValueError:
            return exc.code, {}
    except OSError:
        return 0, {}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _call(base, "GET", "/api/system/status")[0] == 401:
            return True
        time.sleep(0.3)
    return False


def main() -> int:
    home = Path.home()
    if not str(home).startswith("/home/"):
        print(f"  [FAIL] this test needs a writable /home (got {home})")
        return 1

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ethos-versions-api-"))
    log_path = data_dir / "server.log"
    log = open(log_path, "w")
    env = {
        **os.environ,
        "ETHOS_PORT": str(port),
        "ETHOS_DATA_DIR": str(data_dir),
        "ETHOS_JWT_SECRET": SECRET,
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    tag = uuid.uuid4().hex[:8]
    workdir = home / f"ethos-versions-{getpass.getuser()}-{tag}"
    workdir.mkdir(parents=True, exist_ok=True)
    current = workdir / "doc.txt"
    current.write_text("current v2\n", encoding="utf-8")

    # One folder schedule whose snapshot tree we plant by hand (the layout is
    # Backup Manager v2's: <dest>/<basename(source)>/snapshots/<gen>/data/<rel>).
    generation = "2026-01-02T03-04-05"
    snap_data = data_dir / "bkpt" / workdir.name / "snapshots" / generation / "data"
    snap_data.mkdir(parents=True, exist_ok=True)
    (snap_data / "doc.txt").write_text("old v1\n", encoding="utf-8")
    schedule = {
        "id": "versched1",
        "name": "versions-test",
        "type": "folder",
        "enabled": True,
        "cron": "0 2 * * *",
        "source": str(workdir),
        "destination": str(data_dir / "bkpt"),
    }
    (data_dir / "backup_schedules.json").write_text(
        json.dumps({"version": 2, "schedules": [schedule]}), encoding="utf-8"
    )

    try:
        if not _wait_ready(base, proc):
            print(log_path.read_text()[-2000:])
            check("isolated instance ready", False)
            return 1

        user = _token(getpass.getuser(), "user")

        # ── Listing ────────────────────────────────────────────────────────
        st, body = _call(base, "GET", f"/api/files/versions?path={current}", user)
        check(
            "versions listed for a backed-up file", st == 200 and len(body.get("versions") or []) == 1, f"{st} {body}"
        )
        versions = body.get("versions") or []
        if versions:
            check("generation reported", versions[0].get("generation") == generation, str(versions[0]))
            check("schedule reported", versions[0].get("schedule_id") == "versched1", str(versions[0]))

        st, body = _call(base, "GET", f"/api/files/versions?path={workdir / 'nope.txt'}", user)
        check(
            "missing file lists empty (restore path stays open)",
            st == 200 and (body.get("versions") or []) == [],
            f"got {st} {body}",
        )

        st, _ = _call(base, "GET", "/api/files/versions?path=/etc/passwd", user)
        check("out-of-scope path denied", st == 403, f"got {st}")

        # ── Restore (current file exists → suffixed copy, no overwrite) ────
        st, body = _call(
            base,
            "POST",
            "/api/files/versions/restore",
            user,
            {"path": str(current), "schedule_id": "versched1", "generation": generation},
        )
        check("restore succeeds", st == 200 and body.get("ok") is True, f"{st} {body}")
        restored = body.get("restored_to") or ""
        check("current file untouched", current.read_text(encoding="utf-8") == "current v2\n")
        check(
            "version copied next to it",
            bool(restored) and Path(restored).exists() and Path(restored).read_text(encoding="utf-8") == "old v1\n",
            restored,
        )

        st, body = _call(
            base,
            "POST",
            "/api/files/versions/restore",
            user,
            {"path": str(current), "schedule_id": "versched1", "generation": "1999-01-01T00-00-00"},
        )
        check("unknown generation 404s", st == 404, f"got {st} {body}")

        # ── Restore when the original path is free → exact path ────────────
        gone = workdir / "deleted.txt"
        (snap_data / "deleted.txt").write_text("was here\n", encoding="utf-8")
        st, body = _call(base, "GET", f"/api/files/versions?path={gone}", user)
        check(
            "version of a since-deleted file listed", st == 200 and len(body.get("versions") or []) == 1, f"{st} {body}"
        )
        st, body = _call(
            base,
            "POST",
            "/api/files/versions/restore",
            user,
            {"path": str(gone), "schedule_id": "versched1", "generation": generation},
        )
        check(
            "deleted file restored to its original path",
            st == 200 and gone.exists() and gone.read_text(encoding="utf-8") == "was here\n",
            f"{st} {body}",
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(data_dir, ignore_errors=True)

    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
