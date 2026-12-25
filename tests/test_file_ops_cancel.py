"""Regression test — cooperative cancel for batch file ops (ethos-nas#460).

Covers the acceptance criteria of #460:
1. POST /api/files/ops/{op_id}/cancel answers with a snapshot and settles the
   op as 'cancelled' (or 'done' when the batch already finished — the endpoint
   contract, same pattern as the disk-clean cancel test).
2. Deterministic service-level proof: a cancel requested mid-batch stops the
   worker after the current item — status 'cancelled', partial result, every
   landed item present at its destination, no '.part' leftovers.
3. A cancelled move keeps its undo entries for exactly the items that moved
   (no inconsistent state behind a cancel).

Run:  ETHOS_TEST_PASSWORD=... .venv/bin/python tests/test_file_ops_cancel.py
      ETHOS_TEST_BASE=http://127.0.0.1:9002 to target an isolated instance.
"""

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fixture_remote import FixtureBackend

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
TOKEN_ENV = os.environ.get("ETHOS_TEST_TOKEN", "").strip()


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


PASS = "" if TOKEN_ENV else _require_test_password()

# Fixtures must live where the SERVER can see them: guest-side when the target
# is the QA VM, host /tmp for a local isolated instance.
FX = FixtureBackend.from_env(BASE, USER, PASS)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def api(method: str, path: str, token: str | None = None, body: dict | None = None):
    """JSON request helper → (status, parsed body or None)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, None


def _wait_op_done(token: str, op_id: str, timeout_s: float = 30.0) -> dict | None:
    """Poll GET /api/files/ops/{op_id} until it leaves 'running' (bounded)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status, snap = api("GET", f"/api/files/ops/{op_id}", token)
        if status == 200 and snap and snap.get("status") != "running":
            return snap
        time.sleep(0.3)
    return None


def _api_write_file(token: str, path: str, content: str) -> int:
    """Create a file through the API (touch + content write)."""
    status, _ = api("POST", "/api/files/touch", token, {"path": path})
    if status != 200:
        return status
    status, _ = api("PUT", "/api/files/content", token, {"path": path, "content": content})
    return status


def _login(token: str | None) -> str | None:
    if TOKEN_ENV:
        return TOKEN_ENV
    status, login = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if status != 200 or not login:
        print(f"  [FAIL] login — HTTP {status}")
        return None
    return login.get("token") or login.get("access_token")


# ── Part A — HTTP endpoint contract (fail-before: route does not exist) ──────


def _http_cancel_checks(token: str, check) -> None:
    fixture = FX.scoped_tmpdir(prefix="ethos-cancel-api-", writable=True)
    dest_dir = os.path.join(fixture, "dest")
    sources = []
    try:
        FX.mkdir_p(dest_dir)
        for i in range(5):
            p = os.path.join(fixture, f"item{i}.txt")
            if _api_write_file(token, p, f"content-{i}" * 20) != 200:
                check("API fixture files created", False, p)
                return
            sources.append(p)
        check("API fixture files created", True)

        status, body = api("POST", "/api/files/copy", token, {"sources": sources, "dest_dir": dest_dir})
        op_id = (body or {}).get("op_id") if status == 200 else None
        check("copy started", bool(op_id), f"HTTP {status} {body}")
        if not op_id:
            return

        # Cancel immediately — the batch may already be done on a fast host;
        # the endpoint must answer with a snapshot either way (disk-clean pattern).
        status, snap = api("POST", f"/api/files/ops/{op_id}/cancel", token)
        check(
            "cancel endpoint answers 200 + snapshot",
            status == 200 and bool(snap) and snap.get("op_id") == op_id and "action" in (snap or {}),
            f"HTTP {status} {snap}",
        )

        final = _wait_op_done(token, op_id)
        check(
            "op settles as done|cancelled",
            bool(final) and final.get("status") in ("done", "cancelled"),
            str(final and final.get("status")),
        )
        # Whatever the race outcome: no inconsistent state — every ok item landed.
        if final:
            landed = [d["name"] for d in final.get("details", []) if d.get("status") == "ok"]
            missing = [n for n in landed if not FX.exists(os.path.join(dest_dir, n))]
            check("all ok items landed (no inconsistent state)", not missing, str(missing))

        status, _ = api("POST", "/api/files/ops/deadbeef00/cancel", token)
        check("cancel unknown op → 404", status == 404, f"HTTP {status}")
    finally:
        status, body = api("DELETE", "/api/files", token, {"paths": [fixture]})
        op_id = (body or {}).get("op_id") if status == 200 else None
        if op_id:
            _wait_op_done(token, op_id)
        if FX.exists(fixture):
            FX.rmtree(fixture)


# ── Part B/C — deterministic service-level cancel (no HTTP race) ─────────────


def _make_batch(tmp: str, count: int = 12) -> tuple[list[str], str, str]:
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    os.makedirs(src)
    os.makedirs(dst)
    sources = []
    for i in range(count):
        p = os.path.join(src, f"item{i:02d}.bin")
        with open(p, "wb") as f:
            f.write(b"x" * 4096)
        sources.append(p)
    return sources, src, dst


def _run_cancelled_op(files_service, action: str, sources: list[str], dst: str, username: str = "") -> dict:
    """Run a batch worker with the first item blocked, cancel mid-flight.

    ``_unique_dest`` is the first thing every worker does per item — blocking
    it on the first call gives a deterministic window to request the cancel
    while item 0 is still in flight, then release and let the worker finish
    item 0 and observe the flag between items.
    """
    worker = {"copy": files_service._copy_worker, "move": files_service._move_worker}[action]
    op = {
        "op_id": f"svc-{action}",
        "action": action,
        "status": "running",
        "dest_dir": dst,
        "sources": sources,
        "total": len(sources),
        "index": 0,
        "current": None,
        "bytes_total": 0,
        "bytes_done": 0,
        "succeeded": 0,
        "failed": 0,
        "details": [],
        "started": time.time(),
        "username": username,
        "cancel_requested": False,
    }
    files_service._ops[op["op_id"]] = op
    blocked = threading.Event()
    release = threading.Event()
    original = files_service._unique_dest
    calls = {"n": 0}

    def _blocking_unique(dest_dir: str, name: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            blocked.set()
            release.wait(timeout=15)
        return original(dest_dir, name)

    files_service._unique_dest = _blocking_unique
    try:
        t = threading.Thread(target=worker, args=(op,), daemon=True)
        t.start()
        if not blocked.wait(timeout=10):
            raise AssertionError("worker never reached the first item")
        snap = files_service.cancel_file_op(op["op_id"])
        release.set()
        t.join(timeout=30)
        return {"op": op, "snap": snap, "alive": t.is_alive()}
    finally:
        files_service._unique_dest = original
        files_service._ops.pop(op["op_id"], None)


def _service_cancel_checks(files_service, file_undo, check) -> None:
    with tempfile.TemporaryDirectory(prefix="ethos-cancel-svc-") as tmp:
        sources, src, dst = _make_batch(tmp)
        res = _run_cancelled_op(files_service, "copy", sources, dst)
        op, snap = res["op"], res["snap"]
        check("cancel_file_op returns snapshot", bool(snap) and snap.get("op_id") == op["op_id"])
        check("worker exited after cancel", not res["alive"])
        check("op settles as cancelled", op["status"] == "cancelled", op["status"])
        check(
            "batch stopped early with partial result",
            op["succeeded"] == 1 and op["failed"] == 0 and op["succeeded"] < len(sources),
            f"succeeded={op['succeeded']} failed={op['failed']}",
        )
        landed = [d["name"] for d in op["details"] if d["status"] == "ok"]
        missing = [n for n in landed if not os.path.exists(os.path.join(dst, n))]
        check("landed item exists at destination", landed and not missing, str(missing))
        parts = [f for _r, _d, fs in os.walk(dst) for f in fs if f.endswith(".part")]
        check("no .part leftovers", not parts, str(parts))
        untouched = [p for p in sources[1:] if os.path.exists(p)]
        check("unprocessed sources untouched (copy)", len(untouched) == len(sources) - 1)

    check("cancel unknown op → None", files_service.cancel_file_op("no-such-op") is None)

    # Cancelled MOVE: every landed item keeps its undo entry, nothing else.
    with tempfile.TemporaryDirectory(prefix="ethos-cancel-move-") as tmp:
        sources, src, dst = _make_batch(tmp)
        user = f"cancel-move-{os.getpid()}"
        res = _run_cancelled_op(files_service, "move", sources, dst, username=user)
        op = res["op"]
        check("cancelled move settles as cancelled", op["status"] == "cancelled", op["status"])
        moved_name = os.path.basename(sources[0])
        check(
            "moved item left its source and landed in dest",
            not os.path.exists(sources[0]) and os.path.exists(os.path.join(dst, moved_name)),
        )
        entry = file_undo.pop_undo(user)
        items = (entry or {}).get("items") or []
        check(
            "undo stack holds exactly the landed item",
            len(items) == 1 and items[0].get("dst", "").endswith(moved_name),
            str(entry),
        )


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    token = _login(None)
    if not token:
        return 1

    print("Step A: HTTP cancel endpoint contract (#460 AC1)")
    _http_cancel_checks(token, check)

    print("Step B: deterministic service-level cancel (AC1 + AC3)")
    # The service part imports the repo modules in-process — isolate its state.
    os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-cancel-data-"))
    os.environ.setdefault("ETHOS_JWT_SECRET", "file-ops-cancel-test")
    sys.path.insert(0, ROOT)
    from backend.services import files_service, file_undo  # noqa: E402

    _service_cancel_checks(files_service, file_undo, check)

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) — {', '.join(failures)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
