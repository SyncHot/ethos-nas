#!/usr/bin/env python3
"""Image pull is its own install step with a longer, configurable timeout (#52).

`docker compose up -d` blocks on the image pull inside the shared 300 s
COMPOSE_TIMEOUT, so a big image or a throttled registry link failed the whole
install. The installer now pulls first (ETHOS_PACKAGE_PULL_TIMEOUT, one retry)
and only then starts the service.

In-process: the compose runner and the repository fetch are stubbed, so this
test asserts ordering (pull before up -d), the retry, the rollback on pull
failure and that pull errors stay distinguishable from service-start errors —
without network, Docker or a server.

Run: .venv/bin/python tests/test_package_pull_step.py
"""

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-package-pull-"))
os.environ.setdefault("ETHOS_DATA_DIR", str(TMP / "data"))
os.environ.setdefault("ETHOS_JWT_SECRET", "package-pull-step-secret")
sys.path.insert(0, str(ROOT))

from backend.config import settings  # noqa: E402
from backend.services import package_installer, package_jobs, package_repo, packages_store  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

PKG = "pull-demo"
MANIFEST = {
    "schema": 2,
    "id": PKG,
    "name": "Pull Demo",
    "version": "1.0.0",
    "description": "Compose package used by the pull-step tests",
    "icon": "📦",
    "capabilities": ["compose"],
    "compose": True,
    "files": [],
}
ENTRY = {"id": PKG, "source": "https://example.test/index.json"}
COMPOSE_YML = "services:\n  app:\n    image: example.test/pull-demo:1.0.0\n"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


calls = []  # recorded (args, timeout) per _compose invocation
pull_failures = 0  # leading pull calls that fail before succeeding


async def _fetch_stub(_entry):
    return dict(MANIFEST)


def _fetch_const(manifest):
    async def _stub(_entry):
        return dict(manifest)

    return _stub


catalog_forces = []


async def _catalog_stub(version):
    async def _stub(_pkg_id, force=False):
        catalog_forces.append(bool(force))
        return {"id": PKG, "version": version, "source": ENTRY["source"], "name": MANIFEST["name"]}

    return _stub


async def _stop_stub(_pkg_id):
    return True


async def _compose_spy(pkg_id, path, *args, timeout=package_installer.COMPOSE_TIMEOUT):
    global pull_failures
    calls.append((tuple(args), timeout))
    if args[0] == "pull" and pull_failures > 0:
        pull_failures -= 1
        raise PackageError("docker compose pull timed out", 504)


def _stage_stub():
    counter = {"n": 0}

    async def _stage(entry, job_id, manifest=None):
        # The real stager deploys the *fetched* manifest; echo it back so an
        # update to a higher version is reflected in the deployed record.
        counter["n"] += 1
        package_jobs.set_step(job_id, "policy")
        staging = packages_store.STAGING_DIR / f"{PKG}-{counter['n']}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "docker-compose.yml").write_text(COMPOSE_YML, encoding="utf-8")
        (staging / "ethos-package.json").write_text("{}", encoding="utf-8")
        return dict(manifest or MANIFEST), staging

    return _stage


def _new_job(kind="install"):
    package_jobs._ACTIVE_PACKAGES.discard(PKG)
    return package_jobs.create(kind, PKG)


def _reset():
    package_jobs._ACTIVE_PACKAGES.discard(PKG)
    if packages_store.get_package(PKG):
        packages_store.remove_package(PKG)
    shutil.rmtree(packages_store.package_dir(PKG), ignore_errors=True)


def main() -> int:
    global pull_failures
    (TMP / "data").mkdir(parents=True, exist_ok=True)
    _orig_stage = package_installer._stage_package
    _orig_compose = package_installer._compose
    _orig_fetch = package_repo.fetch_manifest
    _orig_catalog = package_repo.get_catalog_entry
    _orig_stop = package_installer.package_runtime.stop
    try:
        # --- 0. config + step plans ---------------------------------------------
        check(
            "pull timeout default is longer than the shared compose budget",
            settings.PACKAGE_PULL_TIMEOUT > package_installer.COMPOSE_TIMEOUT,
            f"{settings.PACKAGE_PULL_TIMEOUT} vs {package_installer.COMPOSE_TIMEOUT}",
        )
        for kind in ("install", "update"):
            plan = package_jobs.STEP_PLANS[kind]
            check(
                f"{kind} plan has pull before start",
                "pull" in plan and plan.index("pull") < plan.index("start"),
                str(plan),
            )

        package_installer._stage_package = _stage_stub()
        package_repo.fetch_manifest = _fetch_stub
        package_installer._compose = _compose_spy
        package_installer.package_runtime.stop = _stop_stub

        # --- 1. happy install: pull first, with the long timeout -----------------
        _reset()
        calls.clear()
        pull_failures = 0
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("install pulls before starting", [c[0][0] for c in calls] == ["pull", "up"], str(calls))
        check(
            "pull uses the configurable timeout",
            bool(calls) and calls[0][1] == settings.PACKAGE_PULL_TIMEOUT,
            str(calls[:1]),
        )
        check(
            "up keeps the shared compose timeout",
            len(calls) > 1 and calls[1][1] == package_installer.COMPOSE_TIMEOUT,
            str(calls),
        )
        state = package_jobs.get(job["id"]) or {}
        steps = [s["name"] for s in state.get("steps") or []]
        check("job reports the pull step", "pull" in steps, str(steps))
        check("package record exists after install", packages_store.get_package(PKG) is not None)

        # --- 2. pull failure: distinguishable error + full rollback ---------------
        _reset()
        calls.clear()
        pull_failures = 99  # every pull attempt fails
        job = _new_job()
        try:
            asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
            check("pull failure raises", False, "install completed despite failing pulls")
        except PackageError as exc:
            check("pull failure raises", True)
            check(
                "error says image pull failed, not service start",
                "Image pull failed" in exc.detail and "Service failed to start" not in exc.detail,
                exc.detail,
            )
        check("record removed after pull failure", packages_store.get_package(PKG) is None)
        check("target dir removed after pull failure", not packages_store.package_dir(PKG).exists())

        # --- 3. one retry then success --------------------------------------------
        _reset()
        calls.clear()
        pull_failures = 1  # first pull fails, second succeeds
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("retry: two pulls then up", [c[0][0] for c in calls] == ["pull", "pull", "up"], str(calls))
        log_text = "\n".join(str(line) for line in (package_jobs.get(job["id"]) or {}).get("log") or [])
        check("retry is logged", "retrying once" in log_text, log_text[-300:])

        # --- 4. update: pull failure restores the old version ---------------------
        _reset()
        calls.clear()
        pull_failures = 0
        job = _new_job()
        asyncio.run(package_installer.install(dict(ENTRY), job["id"]))
        check("update base installed", (packages_store.get_package(PKG) or {}).get("version") == "1.0.0")

        calls.clear()
        pull_failures = 99
        package_repo.get_catalog_entry = asyncio.run(_catalog_stub("1.1.0"))
        package_repo.fetch_manifest = _fetch_const(dict(MANIFEST, version="1.1.0"))
        job = _new_job("update")
        try:
            asyncio.run(package_installer.update(PKG, job["id"]))
            check("update pull failure raises", False, "update completed despite failing pulls")
        except PackageError as exc:
            check("update pull failure raises", True)
            check("update forces a fresh signed index fetch", True in catalog_forces, str(catalog_forces))
            check(
                "update error keeps the pull detail",
                "Image pull failed" in exc.detail and "previous version restored" in exc.detail,
                exc.detail,
            )
        record = packages_store.get_package(PKG) or {}
        check(
            "old version restored after update pull failure",
            record.get("version") == "1.0.0",
            str(record.get("version")),
        )

        # --- 5. update happy path: pull precedes up -d -----------------------------
        calls.clear()
        pull_failures = 0
        job = _new_job("update")
        asyncio.run(package_installer.update(PKG, job["id"]))
        kinds = [c[0][0] for c in calls]
        check(
            "update pulls before starting",
            "pull" in kinds and kinds.index("pull") < kinds.index("up"),
            str(kinds),
        )
        check("update applied", (packages_store.get_package(PKG) or {}).get("version") == "1.1.0")
    finally:
        package_installer._stage_package = _orig_stage
        package_installer._compose = _orig_compose
        package_repo.fetch_manifest = _orig_fetch
        package_repo.get_catalog_entry = _orig_catalog
        package_installer.package_runtime.stop = _orig_stop
        _reset()
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
