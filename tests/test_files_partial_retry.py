"""Regression test — partial copy/move failure details + retry failed (#462).

Covers the acceptance criteria of #462:

1. The op snapshot carries per-item failure details (name + reason) so the UI
   can list WHICH files dropped out instead of a bare count — verified at the
   service level (a missing source fails exactly one item) and over HTTP.
2. "Retry failed" semantics: re-running /api/files/copy with ONLY the failed
   subset is accepted and reports its own result (the UI wires this to the
   task-center Retry button — pinned by the static guard below).
3. Full success keeps reporting a clean result (no regression): every detail
   'ok', failed == 0.

Run:  ETHOS_TEST_PASSWORD=... .venv/bin/python tests/test_files_partial_retry.py
      ETHOS_TEST_BASE=http://127.0.0.1:9002 to target an isolated instance.
"""

import json
import os
import re
import sys
import tempfile
import time
import urllib.error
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
FM_OPS_JS = "frontend/static/apps/files/ops.js"  # clipboard ops module (#247)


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
    if status == 200 and login:
        return login.get("token") or login.get("access_token")
    print(f"  [FAIL] login — HTTP {status}")
    return None


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _function_body(src: str, name: str) -> str:
    match = re.search(rf"(?:async )?function {name}\s*\(", src)
    if not match:
        return ""
    idx = match.end() - 1
    depth = 0
    while idx < len(src):
        if src[idx] == "(":
            depth += 1
        elif src[idx] == ")":
            depth -= 1
            if depth == 0:
                break
        idx += 1
    start = src.index("{", idx)
    depth = 0
    for idx in range(start, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    return src[start:]


# ── Part A — static guard: the UI wiring exists (fail-before, no server) ─────


def _static_checks(check) -> None:
    ops_js = _read(FM_OPS_JS)
    transfer = _function_body(ops_js, "_fmPasteTransfer")
    check("paste runs through _fmPasteTransfer", bool(transfer))
    check(
        "partial-failure toast lists failed items with reasons",
        "_fmDeleteReason(d)" in transfer and "failed.slice(0, 3)" in transfer,
    )
    check("toast caps the list with '+N more'", "more)" in transfer and "failed.length - 3" in transfer)
    check(
        "retry re-runs only the failed sources",
        "failedSources" in transfer and "_fmPasteTransfer(op, failedSources" in transfer,
    )
    check(
        "failed names map back to source paths (basename, like the backend)",
        "_fmBaseName" in transfer and "_fmBaseName" in ops_js,
    )
    track = _function_body(ops_js, "_trackFileOp")
    check("op tracker accepts a retry callback", "retry = null" in ops_js)
    check("retry is wired into the task center row", re.search(r"\n\s+retry,", track) is not None)
    paste = _function_body(ops_js, "fmPaste")
    check("fmPaste clears the clipboard only once the op settled", "_fmClearClipboard" in paste)


# ── Part B — service level: partial details + subset retry (deterministic) ───


def _make_op(files_service, action: str, sources: list[str], dest: str) -> dict:
    op = {
        "op_id": f"svc-{action}-{os.getpid()}-{time.time_ns()}",
        "action": action,
        "status": "running",
        "dest_dir": dest,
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
        "cancel_requested": False,
    }
    files_service._ops[op["op_id"]] = op
    return op


def _service_checks(files_service, check) -> None:
    with tempfile.TemporaryDirectory(prefix="ethos-partial-retry-") as tmp:
        src = os.path.join(tmp, "src")
        dst = os.path.join(tmp, "dst")
        os.makedirs(src)
        os.makedirs(dst)
        good = []
        for i in range(2):
            p = os.path.join(src, f"item{i}.txt")
            with open(p, "wb") as f:
                f.write(b"x" * 1024)
            good.append(p)
        missing = os.path.join(src, "gone.txt")  # never created → per-item error

        # Partial batch: one item fails, the other lands.
        op = _make_op(files_service, "copy", good + [missing], dst)
        files_service._copy_worker(op)
        check("partial op settles done with failed=1", op["status"] == "done" and op["failed"] == 1, str(op["status"]))
        check("partial op reports succeeded=2 (the two good items)", op["succeeded"] == len(good), str(op["succeeded"]))
        failed_details = [d for d in op["details"] if d["status"] != "ok"]
        check(
            "failed detail carries name + reason (UI can list it)",
            len(failed_details) == 1
            and failed_details[0].get("name") == "gone.txt"
            and str(failed_details[0].get("status", "")).startswith("error: "),
            str(failed_details),
        )
        ok_names = [d["name"] for d in op["details"] if d["status"] == "ok"]
        check("ok item landed at the destination", ok_names and os.path.exists(os.path.join(dst, ok_names[0])))

        # Retry semantics: re-running with ONLY the failed subset is accepted
        # and reports its own (still failing) result — the UI retry path.
        op2 = _make_op(files_service, "copy", [missing], dst)
        files_service._copy_worker(op2)
        check(
            "retry subset runs and reports failed=1",
            op2["status"] == "done" and op2["failed"] == 1 and op2["succeeded"] == 0,
            f"succeeded={op2['succeeded']} failed={op2['failed']}",
        )

        # No regression: a full-success batch reports a clean result.
        op3 = _make_op(files_service, "copy", good, dst)
        files_service._copy_worker(op3)
        check(
            "full success stays clean (failed=0, all details ok)",
            op3["failed"] == 0 and op3["succeeded"] == 2 and all(d["status"] == "ok" for d in op3["details"]),
            str(op3["details"]),
        )
        files_service._ops.pop(op["op_id"], None)
        files_service._ops.pop(op2["op_id"], None)
        files_service._ops.pop(op3["op_id"], None)


# ── Part C — HTTP contract: snapshot exposes the failure, subset copy works ──


def _http_checks(token: str, check) -> None:
    fixture = FX.scoped_tmpdir(prefix="ethos-partial-retry-", writable=True)
    dest_dir = os.path.join(fixture, "dest")
    try:
        FX.mkdir_p(dest_dir)
        good = os.path.join(fixture, "keep.txt")
        if _api_write_file(token, good, "content") != 200:
            check("API fixture file created", False, good)
            return
        check("API fixture file created", True)
        missing = os.path.join(fixture, "never-created.txt")

        status, body = api("POST", "/api/files/copy", token, {"sources": [good, missing], "dest_dir": dest_dir})
        op_id = (body or {}).get("op_id") if status == 200 else None
        check("partial copy started", bool(op_id), f"HTTP {status} {body}")
        if not op_id:
            return
        final = _wait_op_done(token, op_id)
        check("partial copy settles done", bool(final) and final.get("status") == "done", str(final))
        if final:
            failed = [d for d in final.get("details", []) if d.get("status") != "ok"]
            check(
                "snapshot lists the failed item with name + reason",
                final.get("failed") == 1
                and len(failed) == 1
                and failed[0].get("name") == "never-created.txt"
                and str(failed[0].get("status", "")) != "ok",
                str(final.get("details")),
            )

        # Retry with only the surviving source: clean result (the UI retry path).
        status, body = api("POST", "/api/files/copy", token, {"sources": [good], "dest_dir": dest_dir})
        op_id2 = (body or {}).get("op_id") if status == 200 else None
        check("retry subset copy started", bool(op_id2), f"HTTP {status} {body}")
        if op_id2:
            final2 = _wait_op_done(token, op_id2)
            check(
                "retry subset reports success only",
                bool(final2) and final2.get("failed") == 0 and final2.get("succeeded") == 1,
                str(final2),
            )
    finally:
        status, body = api("DELETE", "/api/files", token, {"paths": [fixture]})
        op_id = (body or {}).get("op_id") if status == 200 else None
        if op_id:
            _wait_op_done(token, op_id)
        if FX.exists(fixture):
            FX.rmtree(fixture)


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    print("Step A: static guard — partial-failure details + retry wiring (#462 AC1/AC2)")
    _static_checks(check)

    token = _login(None)
    if not token:
        return 1

    print("Step B: service-level partial copy + subset retry (AC1/AC2/AC3)")
    os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-partial-retry-data-"))
    os.environ.setdefault("ETHOS_JWT_SECRET", "files-partial-retry-test")
    sys.path.insert(0, ROOT)
    from backend.services import files_service  # noqa: E402

    _service_checks(files_service, check)

    print("Step C: HTTP snapshot contract + subset retry (AC1/AC2)")
    _http_checks(token, check)

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) — {', '.join(failures)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
