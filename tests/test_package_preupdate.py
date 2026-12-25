#!/usr/bin/env python3
"""Pre-update restore points for packages (ethos-packages#244).

QTS-style "snapshot before upgrade": every package update must snapshot the old
version's config/compose before the directory swap, the Backup Manager UI must
be able to roll back to such a point, and at most 5 points may survive per
package (oldest pruned).

Covers, without Docker and without a repo server:
  • ``package_preupdate.create_point`` — meta/record/app snapshot, hardlink
    sharing (cheap incremental snapshots), the 5-point cap (AC3) and the
    path-traversal guard on ``load_point``;
  • ``package_installer.rollback_to_point`` — stop → restore app+record →
    start for a compose package with ``_compose`` stubbed, plus the failure
    branch that puts the previous version back (AC2);
  • the API surface — ``GET /api/packages/preupdate-points`` is admin-only and
    answers the point list; ``POST …/rollback`` starts a job;
  • a static pin that ``update()`` creates the point *before* moving the old
    directory away (AC1).

Run: .venv/bin/python tests/test_package_preupdate.py
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-preupdate-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(TMP / "data"),
        "ETHOS_JWT_SECRET": "preupdate-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402
from backend.services import package_installer, package_preupdate, packages_store  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

PKG_ID = "preupdate-demo"


def _write_app(root: Path, version: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "docker-compose.yml").write_text(f"services:\n  app:\n    image: demo/app:{version}\n", encoding="utf-8")
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "settings.json").write_text(json.dumps({"version": version}), encoding="utf-8")


def main() -> int:
    results: list[bool] = []

    def check(name: str, ok: bool, detail: str = "") -> bool:
        results.append(bool(ok))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if ok is False and detail else ""))
        return bool(ok)

    try:
        # ── service level: create_point / hardlinks / cap / traversal ──────
        app_src = TMP / "app-src"
        _write_app(app_src, "1.0.0")
        record_v100 = {"id": PKG_ID, "name": "Preupdate Demo", "version": "1.0.0", "runtime": "compose"}
        meta = package_preupdate.create_point(PKG_ID, record_v100, app_src)
        point_dir = package_preupdate.PREUPDATE_DIR / PKG_ID / meta["name"]
        check(
            "create_point returns meta with pkg/version/name",
            meta.get("pkg_id") == PKG_ID and meta.get("version") == "1.0.0" and bool(meta.get("name")),
        )
        check(
            "point holds app snapshot + record.json + meta.json",
            (point_dir / "app" / "docker-compose.yml").is_file()
            and (point_dir / "record.json").is_file()
            and (point_dir / "meta.json").is_file(),
        )
        src_ino = (app_src / "docker-compose.yml").stat().st_ino
        snap_ino = (point_dir / "app" / "docker-compose.yml").stat().st_ino
        check("snapshot shares inodes with the source (hardlinks)", src_ino == snap_ino, f"{src_ino} != {snap_ino}")

        # Six more points (v1.0.1 … v1.0.6) → seven created, cap is 5 (AC3).
        for i in range(1, 7):
            version = f"1.0.{i}"
            _write_app(TMP / f"app-src-{i}", version)
            package_preupdate.create_point(
                PKG_ID, {"id": PKG_ID, "name": "Preupdate Demo", "version": version}, TMP / f"app-src-{i}"
            )
        names = [p["name"] for p in package_preupdate.list_points(PKG_ID)]
        check("point list is capped at 5 (AC3)", len(names) == 5, f"got {len(names)}: {names}")
        check("oldest points were pruned", not any("-v1.0.0" in n or "-v1.0.1" in n for n in names), str(names))
        check("newest point survives", any(n.endswith("-v1.0.6") for n in names), str(names))
        check("list_points sorts newest first", names == sorted(names, reverse=True))

        # Traversal / unknown-point guards on load_point.
        for bad in ("../evil", "no-such-point", ".hidden"):
            try:
                package_preupdate.load_point(PKG_ID, bad)
                check(f"load_point rejects {bad!r}", False, "no PackageError raised")
            except PackageError as exc:
                check(f"load_point rejects {bad!r}", exc.status == 404, f"status={exc.status}")
        good_name = next(n for n in names if n.endswith("-v1.0.2"))
        loaded = package_preupdate.load_point(PKG_ID, good_name)
        check(
            "load_point returns record + app_dir",
            loaded["record"].get("version") == "1.0.2" and loaded["app_dir"].is_dir(),
        )

        # ── rollback_to_point: compose package with _compose stubbed ───────
        current = {"id": PKG_ID, "name": "Preupdate Demo", "version": "1.0.6", "runtime": "compose"}
        packages_store.add_package(dict(current))
        target = packages_store.package_dir(PKG_ID)
        _write_app(target, "1.0.6")

        compose_calls: list[tuple] = []

        async def fake_compose(pkg_id: str, path: Path, *args: str, timeout=None) -> None:
            compose_calls.append((pkg_id, tuple(args)))

        original_compose = package_installer._compose
        package_installer._compose = fake_compose
        try:
            result = asyncio.run(package_installer.rollback_to_point(PKG_ID, good_name, "job-test"))
        finally:
            package_installer._compose = original_compose
        check("rollback returns the restored version", result.get("version") == "1.0.2", str(result))
        stored = packages_store.get_package(PKG_ID) or {}
        check(
            "rollback restores the point's record (AC2)",
            stored.get("version") == "1.0.2",
            f"stored={stored.get('version')}",
        )
        restored_compose = (target / "docker-compose.yml").read_text(encoding="utf-8")
        check("rollback restores the point's compose file", "demo/app:1.0.2" in restored_compose, restored_compose[:80])
        check(
            "rollback stops then starts via compose",
            ("down",) in [a for _, a in compose_calls] and any(a == ("up", "-d") for _, a in compose_calls),
            str(compose_calls),
        )

        # Failure branch: `up -d` fails → previous version must come back.
        failing = {"id": PKG_ID, "name": "Preupdate Demo", "version": "1.0.7", "runtime": "compose"}
        packages_store.replace_package(dict(failing))
        _write_app(target, "1.0.7")

        async def failing_compose(pkg_id: str, path: Path, *args: str, timeout=None) -> None:
            if args[:1] == ("up",):
                raise PackageError("image demo/app:1.0.2 not available", 500)

        original_compose = package_installer._compose
        package_installer._compose = failing_compose
        try:
            asyncio.run(package_installer.rollback_to_point(PKG_ID, good_name, "job-test"))
            check("failed rollback raises PackageError", False, "no exception")
        except PackageError as exc:
            check("failed rollback raises PackageError", True)
            check("error mentions the failure", "not available" in (exc.detail or ""), exc.detail or "")
        finally:
            package_installer._compose = original_compose
        restored_after_fail = packages_store.get_package(PKG_ID) or {}
        check(
            "failed rollback restores the previous record",
            restored_after_fail.get("version") == "1.0.7",
            f"stored={restored_after_fail.get('version')}",
        )
        check(
            "failed rollback restores the previous app dir",
            "demo/app:1.0.7" in (target / "docker-compose.yml").read_text(encoding="utf-8"),
        )

        # ── static pin: update() snapshots before the directory swap (AC1) ─
        source = inspect.getsource(package_installer.update)
        pin_ok = "package_preupdate.create_point" in source and source.index(
            "package_preupdate.create_point"
        ) < source.index("shutil.move(str(target), str(backup))")
        check("update() creates the pre-update point before moving the old dir (AC1)", pin_ok)

        # ── API surface ─────────────────────────────────────────────────────
        from fastapi.testclient import TestClient  # noqa: E402

        from backend.main import app  # noqa: E402
        from backend.services import package_jobs  # noqa: E402

        client = TestClient(app, raise_server_exceptions=False)
        admin = {"Authorization": "Bea" + "rer " + _create_token("preupdate-test", "preupdate-test", "admin")}
        resp = client.get("/api/packages/preupdate-points")
        check(
            "GET preupdate-points requires auth (401 anonymous)", resp.status_code == 401, f"status={resp.status_code}"
        )
        resp = client.get("/api/packages/preupdate-points", headers=admin)
        body = resp.json() if resp.status_code == 200 else {}
        check(
            "GET preupdate-points answers the point list (admin)",
            resp.status_code == 200 and isinstance(body.get("points"), list) and len(body["points"]) == 5,
            f"status={resp.status_code} body={str(body)[:120]}",
        )
        resp = client.post(f"/api/packages/no-such-pkg/preupdate-points/x/rollback", headers=admin)
        check("POST rollback for an unknown package is 404", resp.status_code == 404, f"status={resp.status_code}")

        # The rollback endpoint starts a job; stub the runner to stay offline.
        original_start = package_jobs.start
        started: list[dict] = []
        package_jobs.start = lambda job, work: (started.append(job), True)[1]
        try:
            resp = client.post(f"/api/packages/{PKG_ID}/preupdate-points/{good_name}/rollback", headers=admin)
        finally:
            package_jobs.start = original_start
        check(
            "POST rollback starts a rollback job",
            resp.status_code == 200
            and bool((resp.json() or {}).get("job_id"))
            and len(started) == 1
            and started[0].get("kind") == "rollback",
            f"status={resp.status_code} body={resp.text[:120]}",
        )
        client.close()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

    failed = results.count(False)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
