"""Regression test — File Manager UX gaps #45: undo + on-demand dir sizes.

Covers the three remaining acceptance criteria of ethos-nas#45:
1. Owner + permissions columns — the listing payload carries ``owner`` and
   ``permissions`` per item (the list view renders them; the CSS classes
   ``.fm-col-owner``/``.fm-col-perm`` already existed).
2. Undo for move/rename — PUT /api/files/rename and POST /api/files/move
   record an undo entry (services/file_undo.py); POST /api/files/undo puts
   the item back. A stale entry (destination gone) is discarded with 409.
3. On-demand directory sizes — GET /api/files/stat?dir_size=1 returns
   ``dir_size_bytes`` (+ ``dir_size_partial``) for directories; without the
   flag the response shape is unchanged.

Run:  ETHOS_TEST_PASSWORD=... .venv/bin/python tests/test_file_undo.py
      ETHOS_TEST_BASE=http://127.0.0.1:9002 to target an isolated instance.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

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
# is the QA VM (#107), host /tmp for a local isolated instance.
FX = FixtureBackend.from_env(BASE, USER, PASS)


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
        time.sleep(0.5)
    return None


def _api_write_file(token: str, path: str, content: str) -> int:
    """Create a file through the API (touch + content write).

    Files made this way are owned by the ethos-nas service user — exactly the
    real UI flow. That matters on hardened homes where subdirectories carry the
    sticky bit: the service can only rename/unlink files it owns there, and
    fixtures written over SSH (user-owned) would hit EPERM on move-back even
    though every real cut→paste behaves the same way.
    """
    status, _ = api("POST", "/api/files/touch", token, {"path": path})
    if status != 200:
        return status
    status, _ = api("PUT", "/api/files/content", token, {"path": path, "content": content})
    return status


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    if TOKEN_ENV:
        token = TOKEN_ENV
        check("using ETHOS_TEST_TOKEN", True)
    else:
        status, login = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
        if status != 200 or not login:
            print(f"  [FAIL] login — HTTP {status}")
            return 1
        token = login.get("token") or login.get("access_token")
        check("login", bool(token))
        if not token:
            return 1

    fixture = FX.scoped_tmpdir(prefix="ethos-undo-", writable=True)
    data_dir = os.path.join(fixture, "data")
    dest_dir = os.path.join(fixture, "dest")
    a_txt = os.path.join(fixture, "a.txt")
    x_bin = os.path.join(data_dir, "x.bin")
    y_bin = os.path.join(data_dir, "y.bin")

    try:
        print("Step 0: drain leftover undo entries from earlier tests/runs")
        for _ in range(10):
            status, body = api("POST", "/api/files/undo", token)
            if status == 404:
                break
            if status == 200:
                # An earlier test left an undoable live entry behind; drain it so
                # the stack assertions below start from a known-empty state.
                print(f"  [warn] drained leftover undo entry: {body}")
        FX.mkdir_p(data_dir)
        FX.mkdir_p(dest_dir)
        check(
            "API-created fixture files",
            all(
                _api_write_file(token, p, c) == 200
                for p, c in (
                    (a_txt, "0123456789"),  # 10 bytes
                    (x_bin, "x" * 100),  # 100 bytes
                    (y_bin, "y" * 250),
                )  # 250 bytes → data/ = 350
            ),
        )

        print("Step 1: listing carries owner + permissions (#45 AC1)")
        status, body = api("GET", f"/api/files?path={urllib.parse.quote(fixture)}", token)
        files = (body or {}).get("files") or []
        by_name = {f.get("name"): f for f in files}
        check("listing ok", status == 200 and "a.txt" in by_name, f"HTTP {status}")
        entry = by_name.get("a.txt") or {}
        check("item has owner", bool(entry.get("owner")), str(entry))
        check("item has permissions", bool(entry.get("permissions")), str(entry))

        print("Step 2: on-demand directory size (#45 AC3)")
        status, body = api("GET", f"/api/files/stat?path={urllib.parse.quote(data_dir)}", token)
        check(
            "stat without dir_size keeps shape (no dir_size_bytes)",
            status == 200 and "dir_size_bytes" not in (body or {}),
            str(body),
        )
        status, body = api("GET", f"/api/files/stat?path={urllib.parse.quote(data_dir)}&dir_size=1", token)
        check("stat dir_size=1 returns bytes", status == 200 and (body or {}).get("dir_size_bytes") == 350, str(body))
        check(
            "stat dir_size reports item_count + not partial",
            (body or {}).get("item_count") == 2 and (body or {}).get("dir_size_partial") is False,
            str(body),
        )

        print("Step 3: rename → undo restores the old name (#45 AC2)")
        renamed = os.path.join(fixture, "renamed.txt")
        status, body = api("PUT", "/api/files/rename", token, {"path": a_txt, "new_name": "renamed.txt"})
        check("rename ok", status == 200 and FX.exists(renamed) and not FX.exists(a_txt), f"HTTP {status} {body}")
        status, body = api("POST", "/api/files/undo", token)
        check(
            "undo ok (1 item, kind=rename)",
            status == 200 and (body or {}).get("undone") == 1 and (body or {}).get("kind") == "rename",
            f"HTTP {status} {body}",
        )
        check("old name restored", FX.exists(a_txt) and not FX.exists(renamed))

        print("Step 4: move → undo restores the original location (#45 AC2)")
        status, body = api("POST", "/api/files/move", token, {"sources": [a_txt], "dest_dir": dest_dir})
        check("move started", status == 200 and bool((body or {}).get("op_id")), f"HTTP {status} {body}")
        snap = _wait_op_done(token, (body or {}).get("op_id", ""))
        check("move finished cleanly", bool(snap and snap.get("succeeded") == 1 and snap.get("failed") == 0), str(snap))
        moved = os.path.join(dest_dir, "a.txt")
        check("file landed in dest", FX.exists(moved) and not FX.exists(a_txt))
        status, body = api("POST", "/api/files/undo", token)
        check(
            "undo ok (1 item, kind=move)",
            status == 200 and (body or {}).get("undone") == 1 and (body or {}).get("kind") == "move",
            f"HTTP {status} {body}",
        )
        check("file back at origin", FX.exists(a_txt) and not FX.exists(moved))

        print("Step 5: stale undo entry is discarded with 409 (#45 AC2)")
        ghost = os.path.join(fixture, "ghost.txt")
        status, _ = api("PUT", "/api/files/rename", token, {"path": a_txt, "new_name": "ghost.txt"})
        check("rename to ghost ok", status == 200 and FX.exists(ghost), f"HTTP {status}")
        FX.remove_file(ghost)  # destination vanishes behind the API's back
        status, body = api("POST", "/api/files/undo", token)
        check("stale undo → 409", status == 409, f"HTTP {status} {body}")
        status, body = api("POST", "/api/files/undo", token)
        check("discarded entry leaves nothing to undo", status == 404, f"HTTP {status} {body}")

        print("Step 6: drain any leftover entries from earlier crashed runs")
        # Fixture paths are uuid-prefixed and removed in finally, so a leftover
        # entry can only be stale (409 → discarded). A 200 here would mean an
        # old entry pointed at a live path — fail loudly instead of moving it.
        for _ in range(3):
            status, body = api("POST", "/api/files/undo", token)
            if status == 404:
                break
            if status == 200:
                check("no leftover undo entry executed", False, f"HTTP {status} {body}")
                break
    finally:
        # Cleanup through the API: the service user owns the fixture files and
        # can rmtree the tree even inside sticky dirs; the SSH-side rm cannot
        # (qa has no sudo on the VM). FX.rmtree is only the fallback.
        status, body = api("DELETE", "/api/files", token, {"paths": [fixture]})
        cleaned = False
        op_id = (body or {}).get("op_id") if status == 200 else None
        if op_id:
            snap = _wait_op_done(token, op_id)
            cleaned = bool(snap and snap.get("failed", 1) == 0) and not FX.exists(fixture)
        if not cleaned:
            print(f"  [warn] API cleanup incomplete (HTTP {status}); falling back to SSH rm")
            FX.rmtree(fixture)

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) — {', '.join(failures)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
