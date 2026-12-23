#!/usr/bin/env python3
"""Concurrent package operations must answer 409, not 500 + traceback (#365).

`package_jobs.create()` raises `PackageError(..., 409)` when another operation
is already running for the same package (and `503` under hard memory pressure).
Before #365 `_start_job()` called it outside any `except PackageError`, so the
exception escaped to ASGI and clients saw a bare 500 with a full traceback
(production evidence: `POST /api/packages/vmm/update` → 500, Dec 22).

This guard boots the app in-process (TestClient, no Docker, no repo server):
  - `POST /api/packages/<id>/update` while the package is busy → HTTP 409 with
    a human-readable detail (fails as 500 before the fix),
  - `POST /api/packages/bulk-delete` with one busy id → 200 with the conflict
    recorded per-id in `errors` (the bulk path must keep working),
  - the busy state is released afterwards and a second request no longer 409s.

Run: .venv/bin/python tests/test_packages_busy_conflict.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-pkg-busy-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(TMP / "data"),
        "ETHOS_JWT_SECRET": "pkg-busy-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402
from backend.services import package_jobs, packages_store  # noqa: E402

PKG_ID = "busy-demo"


def main() -> int:
    results: list[bool] = []

    def check(name: str, ok: bool, detail: str = "") -> bool:
        results.append(bool(ok))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        return bool(ok)

    from fastapi.testclient import TestClient  # noqa: E402

    from backend.main import app  # noqa: E402

    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": "Bea" + "rer " + _create_token("pkg-busy-test", "pkg-busy-test", "admin")}

    packages_store.add_package(
        {
            "id": PKG_ID,
            "name": "Busy Demo",
            "version": "1.0.0",
            "icon": "⏳",
            "description": "concurrency conflict contract",
            "trust": "pinned",
            "ui": {"mode": "window", "port": 18098, "path": "/"},
            "files": [],
        }
    )

    try:
        # Simulate an operation already running for this package — exactly the
        # state `package_jobs.create()` guards against.
        package_jobs._ACTIVE_PACKAGES.add(PKG_ID)

        resp = client.post(f"/api/packages/{PKG_ID}/update", headers=headers)
        check(
            "concurrent update answers 409 (not 500)",
            resp.status_code == 409,
            f"status={resp.status_code} body={resp.text[:200]}",
        )
        check(
            "409 detail is human-readable",
            "already running" in (resp.json().get("detail") or ""),
            f"detail={resp.text[:200]}",
        )

        resp = client.post("/api/packages/bulk-delete", json={"ids": [PKG_ID]}, headers=headers)
        body = resp.json() if resp.status_code == 200 else {}
        errors = {e.get("id"): e.get("error", "") for e in body.get("errors", [])}
        check(
            "bulk-delete reports the conflict per id instead of failing",
            resp.status_code == 200 and "already running" in errors.get(PKG_ID, ""),
            f"status={resp.status_code} body={resp.text[:200]}",
        )

        # Release the busy state and stub out the detached worker (no real
        # docker work in a unit test): create() must now pass, so the request
        # gets past the conflict path instead of 409-ing again.
        package_jobs._ACTIVE_PACKAGES.discard(PKG_ID)
        original_start = package_jobs.start
        package_jobs.start = lambda job, work: False  # noqa: E731 — test stub
        try:
            resp = client.post(f"/api/packages/{PKG_ID}/update", headers=headers)
        finally:
            package_jobs.start = original_start
        check(
            "after release the request is not a busy-conflict 409 anymore",
            resp.status_code != 409 or "already running" not in (resp.json().get("detail") or ""),
            f"status={resp.status_code} body={resp.text[:200]}",
        )
    finally:
        package_jobs._ACTIVE_PACKAGES.discard(PKG_ID)
        client.close()
        shutil.rmtree(TMP, ignore_errors=True)

    failed = results.count(False)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
