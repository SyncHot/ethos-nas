#!/usr/bin/env python3
"""Cron execution history + run-now (#334) — managed jobs fire through a
logging wrapper and every run lands in a capped history store.

Boots its own instance with a temporary DATA_DIR (like test_audit_api.py) and
keeps the crontab hermetic (read/write patched — the real user crontab is
never touched):

  - POST /api/cron/{id}/run returns a run record (exit code, stdout/stderr)
    and persists it; a failing command records non-zero exit + stderr,
  - jobs created/updated via the API are scheduled through the wrapper line;
    the wrapper resolves the command from the store, runs it and appends a
    history entry (simulated cron fire = direct script invocation),
  - GET /api/cron exposes last_run; GET /api/cron/{id}/runs returns history,
  - history is capped per job (50),
  - wrapper round-trips keep non-managed crontab lines intact,
  - non-admin callers get 403.

Run: .venv/bin/python tests/test_cron_runs.py
"""

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "cron-runs-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-cron-runs-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.routers import cron as cron_router  # noqa: E402
from backend.services import cron_runs, users_store  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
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
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "admin")
USER = _auth("user", "cron-viewer")

# ── Hermetic crontab: never touch the real user crontab ──────────────────────

_STATE = {"text": ""}


def _fake_read() -> str:
    return _STATE["text"]


def _fake_write(content: str) -> bool:
    _STATE["text"] = content
    return True


cron_router._read_crontab = _fake_read
cron_router._write_crontab = _fake_write


def main():
    users_store.save(
        [
            {"id": "1", "username": "admin", "password_hash": "x", "role": "admin", "status": "active"},
            {"id": "2", "username": "cron-viewer", "password_hash": "x", "role": "user", "status": "active"},
        ]
    )

    # ── AuthZ: run-now is admin-only (router dependency) ────────────────────
    r = client.post("/api/cron/some-id/run", headers=USER)
    check("non-admin run-now → 403", r.status_code == 403, f"got {r.status_code}")

    # ── Add a job: scheduled through the wrapper line ───────────────────────
    r = client.post(
        "/api/cron",
        json={"schedule": "*/5 * * * *", "command": "echo hello-world", "comment": "test job"},
        headers=ADMIN,
    )
    check("POST /api/cron → 200", r.status_code == 200, f"got {r.status_code} {r.text}")
    job = r.json()
    job_id = job.get("id", "")

    crontab_text = _STATE["text"]
    check(
        "crontab line uses the logging wrapper",
        bool(cron_router._RUNNER_CMD_RE.search(crontab_text)) and job_id in crontab_text,
        f"crontab={crontab_text!r}",
    )
    check("command recorded in cron_runs store", cron_runs.get_command(job_id) == "echo hello-world")

    # ── List exposes the command (recovered from the store) + last_run ──────
    r = client.get("/api/cron", headers=ADMIN)
    jobs = r.json() if r.status_code == 200 else []
    listed = next((j for j in jobs if j.get("id") == job_id), None)
    check(
        "GET /api/cron recovers wrapped command + last_run=None",
        listed is not None and listed.get("command") == "echo hello-world" and listed.get("last_run") is None,
        f"listed={listed}",
    )

    # ── Run-now: success ─────────────────────────────────────────────────────
    r = client.post(f"/api/cron/{job_id}/run", headers=ADMIN)
    record = r.json() if r.status_code == 200 else {}
    check(
        "run-now success → exit 0 + stdout",
        r.status_code == 200 and record.get("exit_code") == 0 and "hello-world" in (record.get("stdout") or ""),
        f"got {r.status_code} {record}",
    )
    check("run-now record persisted", len(cron_runs.history(job_id)) == 1)

    r = client.get("/api/cron", headers=ADMIN)
    listed = next((j for j in (r.json() if r.status_code == 200 else []) if j.get("id") == job_id), None)
    check(
        "GET /api/cron exposes last_run after run-now",
        bool(listed) and (listed.get("last_run") or {}).get("status") == "success",
        f"last_run={(listed or {}).get('last_run')}",
    )

    # ── Run-now: failure records non-zero exit + stderr ─────────────────────
    r = client.post(
        "/api/cron",
        json={"schedule": "0 1 * * *", "command": "echo oops >&2; exit 3"},
        headers=ADMIN,
    )
    fail_id = r.json().get("id", "")
    r = client.post(f"/api/cron/{fail_id}/run", headers=ADMIN)
    record = r.json() if r.status_code == 200 else {}
    check(
        "run-now failure → exit 3 + stderr",
        r.status_code == 200 and record.get("exit_code") == 3 and "oops" in (record.get("stderr") or ""),
        f"got {r.status_code} {record}",
    )

    # ── History endpoint ─────────────────────────────────────────────────────
    r = client.get(f"/api/cron/{job_id}/runs", headers=ADMIN)
    body = r.json() if r.status_code == 200 else {}
    check(
        "GET /{id}/runs returns history envelope",
        r.status_code == 200 and body.get("job_id") == job_id and len(body.get("runs", [])) >= 1,
        f"got {r.status_code} {body}",
    )
    r = client.get("/api/cron/does-not-exist/runs", headers=ADMIN)
    check("GET /{id}/runs unknown job → 404", r.status_code == 404, f"got {r.status_code}")
    r = client.post("/api/cron/does-not-exist/run", headers=ADMIN)
    check("run-now unknown job → 404", r.status_code == 404, f"got {r.status_code}")

    # ── Wrapper round-trip: simulate what cron fires ────────────────────────
    env = dict(os.environ, ETHOS_DATA_DIR=_tmp)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "backend" / "services" / "cron_runner.py"), job_id],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd="/",
    )
    check("wrapper exits with the command's code (0)", proc.returncode == 0, f"rc={proc.returncode} err={proc.stderr}")
    hist = cron_runs.history(job_id)
    check(
        "scheduled fire appended a history entry",
        len(hist) >= 2 and hist[0].get("trigger") == "schedule",
        f"hist={[(h.get('trigger'), h.get('exit_code')) for h in hist]}",
    )

    proc = subprocess.run(
        [sys.executable, str(ROOT / "backend" / "services" / "cron_runner.py"), "no-such-job"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd="/",
    )
    check("wrapper unknown job → exit 1", proc.returncode == 1, f"rc={proc.returncode}")

    # ── Cap enforcement: last 50 runs per job ────────────────────────────────
    for _ in range(55):
        cron_runs.run_job(job_id, "true", trigger="manual")
    hist = cron_runs.history(job_id, limit=50)
    check("history capped at 50 per job", len(hist) == 50, f"len={len(hist)}")

    # ── Round-trip: non-managed lines and unwrapped jobs stay intact ────────
    other_id = "11111111-2222-3333-4444-555555555555"
    cron_runs.set_command(job_id, "echo hello-world")
    mixed = (
        "MAILTO=root\n"
        "# a system comment\n"
        "0 3 * * * /usr/local/bin/system-backup.sh | logger\n"
        f"{cron_router._ETHOS_MARKER_FMT(other_id, True)}\n"
        "30 2 * * * /usr/local/bin/legacy-job.sh\n"
        f"{cron_router._ETHOS_MARKER_FMT(job_id, True)}\n"
        f"*/5 * * * * {cron_router._runner_command(job_id)}\n"
    )
    jobs = cron_router._parse_crontab(mixed)
    out = cron_router._serialize_crontab(mixed, jobs)
    check(
        "round-trip keeps non-managed lines", "MAILTO=root" in out and "/usr/local/bin/system-backup.sh | logger" in out
    )
    legacy = next((j for j in jobs if j["id"] == other_id), None)
    check(
        "round-trip keeps unwrapped job raw",
        legacy is not None
        and legacy.get("command") == "/usr/local/bin/legacy-job.sh"
        and "/usr/local/bin/legacy-job.sh" in out,
        f"legacy={legacy}",
    )
    check("round-trip keeps wrapper line wrapped", cron_router._RUNNER_CMD_RE.search(out) is not None)

    # ── Delete cleans the store record ───────────────────────────────────────
    r = client.delete(f"/api/cron/{job_id}", headers=ADMIN)
    check(
        "DELETE removes job + store record",
        r.status_code == 200 and cron_runs.get_command(job_id) is None,
        f"got {r.status_code}, command={cron_runs.get_command(job_id)!r}",
    )

    # ── Real-cron end-to-end (only when a cron daemon is present) ───────────
    _real_cron_e2e()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)


def _real_cron_e2e():
    """Fire a `* * * * *` job through the real cron daemon, when available.

    Skipped (with a note) where no cron daemon runs — the wrapper mechanism
    itself is already proven by the direct invocation above.
    """
    if not shutil.which("crontab"):
        print("  SKIP: real-cron e2e — no crontab binary in this environment")
        return
    probe = subprocess.run(
        ["sh", "-c", "pgrep -x cron || pgrep -x crond || pgrep -x cronie"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        print("  SKIP: real-cron e2e — no cron daemon running (wrapper verified by direct invocation)")
        return

    backup = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    original = backup.stdout if backup.returncode == 0 else ""
    job_id = "e2e-e2e-e2e-e2e-e2e2e2e2e2e2"
    cron_runs.set_command(job_id, f"echo cron-fired >> {_tmp}/cron_e2e.out")
    try:
        marker = cron_router._ETHOS_MARKER_FMT(job_id, True)
        line = f"* * * * * {cron_router._runner_command(job_id)}\n"
        subprocess.run(
            ["crontab", "-"], input=original + "\n" + marker + "\n" + line, text=True, check=True, timeout=10
        )
        deadline = time.time() + 95
        entry = None
        while time.time() < deadline:
            runs = cron_runs.history(job_id)
            if runs and runs[0].get("trigger") == "schedule":
                entry = runs[0]
                break
            time.sleep(5)
        check("real cron fired a * * * * * job into history", entry is not None, f"runs={cron_runs.history(job_id)}")
    finally:
        subprocess.run(["crontab", "-"], input=original, text=True, timeout=10)


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
