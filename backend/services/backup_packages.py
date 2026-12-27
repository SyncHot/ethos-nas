"""Backup payload for EthOS packages (schedule type `packages`).

A package is not a plain folder: the app lives in `<DATA_DIR>/packages/apps/<id>`
(signed compose file, generated override, `files[]` payload and the manifest
copy), while the state a user cares about is the **data folder** the record
points at — `<DATA_DIR>/packages/data/<id>` or, for an admin-chosen root,
somewhere under `/mnt` — plus the named volumes the compose project mounts.

`docker-compose` schedules cannot see any of that: they filter discovered
projects by the `working_dir` label inside a *source folder* they were given,
and the package data folder is deliberately outside it. This module is the
package-aware payload builder/restorer:

  * select — installed records the schedule covers, with a stable order;
  * snapshot — `app/`, `data/`, `volumes/`, `images/`, `record.json` per package
    plus one `_core.json` (sources, system-deps ownership, package settings);
  * restore — write everything back, register a **missing** package record and
    start it again; an existing record is never overwritten.

Secrets: `record.json` carries `settings_values`, i.e. Grafana's admin password
or a Plex claim token, because a full restore is impossible without them. The
destination is an administrator-chosen folder and is not encrypted — the wizard
says so, and so does `docs/backup.md`.

The engine owns the rsync helper and the manifest shape, so this module imports
it lazily (`_engine()`) instead of at module load; `backup_engine` imports *this*
module at load time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from backend.services import (
    backup_docker,
    package_jobs,
    package_runtime,
    packages_store,
    system_deps,
)
from backend.services.package_schema import PackageError

logger = logging.getLogger("ethos-nas.services.backup_packages")

#: Sub-folders of a package directory that are regenerable and expensive to copy.
APP_EXCLUDES = ("--exclude", ".wheelhouse/")

#: `_core.json` holds the small package-related core stores.
CORE_FILE = "_core.json"
RECORD_FILE = "record.json"

_ACTIVE_JOB_STATES = ("queued", "running")


def _engine():
    """The backup engine module (lazy import — it imports this module at load)."""
    from backend.services import backup_engine

    return backup_engine


def _fail(message: str):
    """Build the engine's operator-facing exception without an import cycle."""
    from backend.services.backup_engine import BackupError

    return BackupError(message)


# ── selection and metadata ───────────────────────────────────────────────────


def select_records(schedule: dict) -> tuple[list[dict], list[str]]:
    """Installed records the schedule covers, plus the ids that went missing.

    `options.packages` is `None` for "every installed package" (mirrors the
    docker type's `projects: null`), otherwise an explicit id list.
    """
    installed = [record for record in packages_store.load_installed() if record.get("id")]
    by_id = {str(record["id"]): record for record in installed}
    wanted = (schedule.get("options") or {}).get("packages")
    if not wanted:
        return sorted(installed, key=lambda record: str(record["id"])), []
    selected = []
    missing = []
    for pkg_id in wanted:
        pkg_id = str(pkg_id)
        record = by_id.get(pkg_id)
        if record is None:
            missing.append(pkg_id)
        else:
            selected.append(record)
    return selected, missing


def active_job_ids() -> set[str]:
    """Packages with an install/update/uninstall job in flight."""
    active: set[str] = set()
    try:
        jobs = package_jobs.list_jobs()
    except Exception:  # a job registry read must never break a backup
        logger.warning("Could not read the package job registry", exc_info=True)
        return active
    for job in jobs or []:
        if str(job.get("status") or "") in _ACTIVE_JOB_STATES and job.get("package_id"):
            active.add(str(job["package_id"]))
    return active


def runtime_of(record: dict) -> str:
    return str(record.get("runtime") or "compose")


def data_folder(record: dict) -> Optional[Path]:
    """The folder a package keeps its state in, or None for a package without one."""
    if not record.get("data"):
        return None
    raw = str(record.get("data_dir") or "").strip()
    if raw:
        return Path(raw)
    try:
        return packages_store.data_dir(str(record["id"]))
    except Exception:  # unreadable/invalid record — treat as "no data folder"
        logger.warning("Could not resolve the data folder of %s", record.get("id"), exc_info=True)
        return None


def _folder_size(path: Optional[Path], timeout: float = 10.0) -> int:
    """`du -sb` with a hard timeout; 0 when the folder is gone or too slow."""
    if path is None or not str(path):
        return 0
    try:
        proc = subprocess.run(["du", "-sb", "--", str(path)], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("du failed for %s", path, exc_info=True)
        return 0
    if proc.returncode != 0:
        return 0
    try:
        return int((proc.stdout or "0").split()[0])
    except (IndexError, ValueError):
        return 0


def _project_map(projects: list[dict]) -> dict[str, dict]:
    return {str(project.get("name") or ""): project for project in projects or []}


def summary_sync(packages: Optional[list[str]] = None) -> list[dict]:
    """Per-package description for the wizard (`GET /api/backup/packages`).

    Volumes and images come from the live containers, so a package that is not
    running right now reports the volumes it *would* mount as empty — the
    snapshot falls back to the previous generation for those.
    """
    records = [record for record in packages_store.load_installed() if record.get("id")]
    if packages:
        wanted = {str(pkg_id) for pkg_id in packages}
        records = [record for record in records if str(record["id"]) in wanted]
    records.sort(key=lambda record: str(record["id"]))
    try:
        projects = _project_map(backup_docker.discover_projects_sync())
    except backup_docker.DockerUnavailable:
        projects = {}
    active = active_job_ids()
    out = []
    for record in records:
        pkg_id = str(record["id"])
        runtime = runtime_of(record)
        project = projects.get(pkg_id) or {}
        if runtime == "compose":
            state = "running" if project.get("containers") else "stopped"
        elif runtime == "venv":
            state = "running" if package_runtime.is_running(pkg_id) else "stopped"
        else:
            state = "ready"
        folder = data_folder(record)
        out.append(
            {
                "id": pkg_id,
                "name": record.get("name") or pkg_id,
                "version": record.get("version") or "",
                "runtime": runtime,
                "state": state,
                "busy": pkg_id in active,
                "data_dir": str(folder) if folder else "",
                "data_bytes": _folder_size(folder),
                "volumes": list(project.get("volumes") or []),
                "images": [image.get("tag") for image in (project.get("images") or [])],
            }
        )
    return out


async def summary(packages: Optional[list[str]] = None) -> list[dict]:
    return await asyncio.to_thread(summary_sync, packages)


# ── snapshot ────────────────────────────────────────────────────────────────


def _core_payload() -> dict:
    """Small package-related core stores, restored merge-only."""
    settings = {}
    try:
        settings = packages_store.load_settings()
    except Exception:
        logger.warning("Could not read the package settings store", exc_info=True)
    return {
        "sources": packages_store.load_sources(),
        "system_deps": system_deps.owned_requirements(),
        "settings": settings,
    }


def _mkdir(path: str) -> None:
    """Create a folder or fail with an operator-readable message."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise _fail(f"Cannot create {path}: {exc.strerror or exc}") from exc


def _write_json(path: str, payload: dict) -> None:
    """Write a JSON file, turning a disk error into an operator-readable failure."""
    tmp_path = None
    try:
        dir_name = os.path.dirname(path) or "."
        fd, tmp_path = tempfile.mkstemp(dir=dir_name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                logger.debug("Could not remove temp file %s after write failure", tmp_path, exc_info=True)
        raise _fail(f"Cannot write {path}: {exc.strerror or exc}") from exc
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                logger.debug("Could not remove temp file %s after write failure", tmp_path, exc_info=True)
        raise


async def _copy_app(engine, schedule: dict, record: dict, base: str, previous_generation: Optional[dict], op) -> int:
    pkg_id = str(record["id"])
    source = str(packages_store.package_dir(pkg_id))
    if not os.path.isdir(source):
        raise _fail(f"{pkg_id}: package folder not found ({source})")
    dest = os.path.join(base, "app")
    _mkdir(dest)
    link_dest = engine._previous_dir(schedule, previous_generation, "packages", engine.safe_name(pkg_id), "app")
    rc, text = await engine._rsync(
        schedule,
        source + "/",
        dest + "/",
        op=op,
        link_dest=link_dest,
        delete=True,
        detail=f"{pkg_id} → app",
        extra=list(APP_EXCLUDES),
    )
    if rc != 0:
        raise _fail(f"{pkg_id}: app copy failed: {engine._rsync_failure(schedule, rc, text)}")
    return engine._parse_stats(text).get("size_bytes", 0)


async def _copy_data(
    engine, schedule: dict, record: dict, base: str, previous_generation: Optional[dict], op
) -> tuple[int, str]:
    pkg_id = str(record["id"])
    folder = data_folder(record)
    if folder is None or not str(folder):
        return 0, ""
    if not os.path.isdir(str(folder)):
        # A missing data folder is not fatal: the package may never have started.
        logger.info("Package %s: data folder %s does not exist yet", pkg_id, folder)
        return 0, str(folder)
    dest = os.path.join(base, "data")
    _mkdir(dest)
    link_dest = engine._previous_dir(schedule, previous_generation, "packages", engine.safe_name(pkg_id), "data")
    rc, text = await engine._rsync(
        schedule, str(folder) + "/", dest + "/", op=op, link_dest=link_dest, delete=True, detail=f"{pkg_id} → data"
    )
    if rc != 0:
        raise _fail(f"{pkg_id}: data copy failed ({folder}): {engine._rsync_failure(schedule, rc, text)}")
    return engine._parse_stats(text).get("size_bytes", 0), str(folder)


async def snapshot(schedule: dict, workspace: str, previous: Optional[dict], op, *, allow_empty: bool = False) -> dict:
    """Write `packages/<id>/{app,data,volumes,images,record.json}` + `_core.json`.

    Packages are quiesced one at a time (`options.quiesce`, default on) and
    started again in `finally` — containers through `docker stop/start`, a venv
    service through the supervisor. A package that cannot be stopped fails the
    run: a half-written database is worse than a failed backup.
    """
    engine = _engine()
    options = schedule.get("options") or {}
    quiesce = bool(options.get("quiesce", True))
    include_images = bool(options.get("include_images", True))

    records, missing = select_records(schedule)
    if missing:
        logger.warning(
            "Backup %s: selected packages not installed any more: %s", schedule.get("id"), ", ".join(missing)
        )
    if not records:
        if allow_empty:
            # A pre-restore snapshot may legitimately have nothing to protect
            # (restoring the first backup onto a freshly rebuilt NAS).
            logger.warning(
                "Backup %s: no selected package is installed — writing an empty generation", schedule.get("id")
            )
            return {"stats": {"size_bytes": 0, "bytes_copied": 0, "files_total": 0}, "packages": []}
        raise _fail("No installed package matches this schedule")

    busy = active_job_ids() & {str(record["id"]) for record in records}
    if busy:
        raise _fail(
            "A package operation is still running for: "
            + ", ".join(sorted(busy))
            + " — finish it first (Packages → Installed)."
        )

    previous_manifest = {}
    if previous:
        previous_manifest = engine.backup_layout.read_manifest(
            engine.backup_layout.generation_path(schedule, previous["generation"])
        )
    previous_packages = {str(entry.get("id")): entry for entry in (previous_manifest.get("packages") or [])}
    try:
        projects = _project_map(await backup_docker.discover_projects())
    except backup_docker.DockerUnavailable as exc:
        logger.warning(
            "Backup %s: docker unavailable (%s) — packages without containers are still copied", schedule.get("id"), exc
        )
        projects = {}

    root = os.path.join(workspace, "packages")
    _mkdir(root)
    totals = {"size_bytes": 0, "bytes_copied": 0, "files_total": 0}
    entries: list[dict] = []
    failed: list[str] = []
    for record in records:
        pkg_id = str(record["id"])
        base = os.path.join(root, engine.safe_name(pkg_id))
        _mkdir(base)
        stopped: dict[str, list[str]] = {"containers": [], "services": []}
        try:
            result = await _snapshot_package(
                engine,
                schedule,
                record,
                projects.get(pkg_id) or {},
                previous_packages.get(pkg_id) or {},
                base,
                previous,
                op,
                options=options,
                quiesce=quiesce,
                include_images=include_images,
                stopped=stopped,
            )
            entries.append(result["entry"])
            for key in totals:
                totals[key] += result["stats"].get(key, 0)
        except engine.OpCancelled:
            raise
        except (engine.BackupError, backup_docker.DockerUnavailable, PackageError, OSError) as exc:
            # One unreadable package used to abort the whole run *and* discard the
            # snapshots of every package already copied. Drop this package's
            # half-written payload, record it, and keep going; the finally below
            # starts again exactly what this package stopped.
            logger.error("Backup %s: package %s failed: %s", schedule.get("id"), pkg_id, exc)
            await asyncio.to_thread(shutil.rmtree, base, True)
            failed.append(str(exc))
        finally:
            await _restart_package(stopped, op)

    if not entries:
        raise _fail(f"All {len(records)} selected package(s) failed: " + "; ".join(failed[:3]))
    core_path = os.path.join(root, CORE_FILE)
    await asyncio.to_thread(_write_json, core_path, _core_payload())
    return {
        "stats": totals,
        "packages": entries,
        "failed": failed,
        "warnings": [f"package skipped — {item}" for item in failed],
    }


async def _snapshot_package(
    engine,
    schedule: dict,
    record: dict,
    project: dict,
    previous_entry: dict,
    base: str,
    previous: Optional[dict],
    op,
    *,
    options: dict,
    quiesce: bool,
    include_images: bool,
    stopped: dict,
) -> dict:
    """Snapshot one package. Anything raised here fails only this package.

    `stopped` collects what was stopped so the caller can start it again even
    when the copy fails (a package left stopped for the length of a whole run is
    a worse outcome than the failed copy itself).
    """
    pkg_id = str(record["id"])
    runtime = runtime_of(record)
    stats = {"size_bytes": 0, "bytes_copied": 0, "files_total": 0}
    op.check()
    if quiesce and runtime == "compose" and project.get("containers"):
        op.set_phase("quiesce", f"stopping {pkg_id}")
        stopped["containers"] += await backup_docker.stop_containers(project["containers"], op)
    elif quiesce and runtime == "venv" and package_runtime.is_running(pkg_id):
        op.set_phase("quiesce", f"stopping {pkg_id}")
        if await package_runtime.stop(pkg_id):
            stopped["services"].append(pkg_id)

    op.set_phase("config", f"{pkg_id} → app")
    app_bytes = await _copy_app(engine, schedule, record, base, previous, op)
    data_bytes, data_dir = await _copy_data(engine, schedule, record, base, previous, op)
    stats["size_bytes"] += app_bytes + data_bytes
    stats["bytes_copied"] += app_bytes + data_bytes

    volumes: list[dict] = []
    volume_names = list(project.get("volumes") or [])
    if not volume_names:
        # The package is stopped or was never started: keep the volume list the
        # previous generation recorded, so a stopped package does not silently
        # lose its volumes.
        volume_names = [str(item.get("volume")) for item in (previous_entry.get("volumes") or []) if item.get("volume")]
        if volume_names:
            logger.info(
                "Package %s: no live containers — reusing %d volume(s) from the previous generation",
                pkg_id,
                len(volume_names),
            )
    if options.get("include_volumes", True):
        for volume in volume_names:
            op.check()
            archive = os.path.join(base, "volumes", f"{engine.safe_name(volume)}.tar.gz")
            op.set_phase("volumes", f"{pkg_id}: {volume}")
            info = await backup_docker.archive_volume(volume, archive, op)
            volumes.append(info)
            stats["size_bytes"] += info["size"]
            stats["bytes_copied"] += info["size"]

    images: list[dict] = []
    if include_images:
        previous_images = {str(image.get("tag")): image for image in (previous_entry.get("images") or [])}
        for image in project.get("images") or []:
            op.check()
            filename = engine.safe_name(str(image["tag"]).replace("/", "__")) + ".tar"
            archive = os.path.join(base, "images", filename)
            op.set_phase("images", f"{pkg_id}: {image['tag']}")
            info = await backup_docker.link_or_save_image(
                image["tag"], image.get("id") or "", archive, previous_images.get(str(image["tag"])), op
            )
            info["id"] = image.get("id") or info.get("id", "")
            images.append(info)
            if not info.get("reused"):
                stats["size_bytes"] += info["size"]
                stats["bytes_copied"] += info["size"]

    record_path = os.path.join(base, RECORD_FILE)
    await asyncio.to_thread(_write_json, record_path, record)
    logger.info(
        "Package backup %s: %s app + data, %d volume(s), %d image(s)",
        schedule.get("id"),
        pkg_id,
        len(volumes),
        len(images),
    )
    return {
        "entry": {
            "id": pkg_id,
            "name": record.get("name") or pkg_id,
            "version": record.get("version") or "",
            "runtime": runtime,
            "data_dir": data_dir,
            "data_present": bool(data_dir),
            "quiesced": bool(quiesce),
            "bytes": app_bytes + data_bytes,
            "volumes": volumes,
            "images": images,
        },
        "stats": stats,
    }


async def _restart_package(stopped: dict, op) -> None:
    """Start again whatever one package's snapshot stopped (success or failure)."""
    for pkg_id in stopped.get("services") or []:
        op.set_phase("quiesce", f"starting {pkg_id}")
        try:
            await package_runtime.start(pkg_id)
        except Exception:
            logger.error("Backup: could not restart the package service %s", pkg_id, exc_info=True)
            _warn_restart(pkg_id)
    containers = stopped.get("containers") or []
    if containers:
        await backup_docker.start_containers(containers, op)


def _warn_restart(pkg_id: str) -> None:
    """Tell the operator a package is left stopped after a backup."""
    try:
        from backend.services.notifications_service import emit_event

        emit_event(
            "warning",
            "Package service did not restart",
            f"The backup stopped {pkg_id} but could not start it again — open Packages and press Start.",
            source="backup",
        )
    except Exception:  # a notification must never mask the original failure
        logger.warning("Could not publish the restart warning for %s", pkg_id, exc_info=True)


# ── restore ─────────────────────────────────────────────────────────────────


def _record_from_snapshot(base: str) -> Optional[dict]:
    path = Path(base) / RECORD_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Package backup: unreadable %s", path, exc_info=True)
        return None
    return data if isinstance(data, dict) and data.get("id") else None


def _restore_core(gen_dir: str) -> dict:
    """Merge-only restore of `_core.json`; never overwrites an existing value."""
    path = Path(gen_dir) / "packages" / CORE_FILE
    report = {"sources": 0, "system_deps": 0}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.info("Package backup: no %s in this generation", path)
        return report
    sources = payload.get("sources") or []
    if sources:
        current = packages_store.load_sources()
        known = {str(source.get("url") or "") for source in current}
        added = [source for source in sources if isinstance(source, dict) and str(source.get("url") or "") not in known]
        if added:
            packages_store.save_sources(current + added)
            report["sources"] = len(added)
            logger.info("Package restore: added %d missing source(s)", len(added))
    owned = payload.get("system_deps") or {}
    if owned:
        report["system_deps"] = system_deps.merge_owned(owned)
    return report


async def restore(schedule: dict, gen_dir: str, manifest: dict, op) -> dict:
    """Restore a `packages` generation in place.

    Order per package: stop → app → data → volumes → images → record → start.
    A missing record is registered (that is how a rebuilt NAS comes back); an
    existing one is kept untouched, so later password changes survive a restore.
    """
    engine = _engine()
    entries = [entry for entry in (manifest.get("packages") or []) if entry.get("id")]
    if not entries:
        raise _fail("This generation contains no packages")
    try:
        projects = _project_map(await backup_docker.discover_projects())
    except backup_docker.DockerUnavailable:
        projects = {}

    restored: list[dict] = []
    stopped_containers: list[str] = []
    stopped_services: list[str] = []
    for entry in entries:
        pkg_id = str(entry["id"])
        record = packages_store.get_package(pkg_id)
        runtime = runtime_of(record or {"runtime": entry.get("runtime")})
        project = projects.get(pkg_id) or {}
        if runtime == "compose" and project.get("containers"):
            stopped_containers += await backup_docker.stop_containers(project["containers"], op)
        elif runtime == "venv" and package_runtime.is_running(pkg_id):
            if await package_runtime.stop(pkg_id):
                stopped_services.append(pkg_id)

    try:
        for entry in entries:
            pkg_id = str(entry["id"])
            base = os.path.join(gen_dir, "packages", engine.safe_name(pkg_id))
            record = packages_store.get_package(pkg_id)
            snapshot_record = _record_from_snapshot(base)
            op.check()

            app_dir = os.path.join(base, "app")
            if os.path.isdir(app_dir):
                target = str(packages_store.package_dir(pkg_id))
                _mkdir(target)
                op.set_phase("restoring", f"{pkg_id} → app")
                rc, text = await engine._rsync(schedule, app_dir + "/", target + "/", op=op, detail=f"{pkg_id} → app")
                if rc != 0:
                    raise _fail(f"{pkg_id}: app restore failed: {text[-300:].strip()}")

            data_dir = os.path.join(base, "data")
            if os.path.isdir(data_dir):
                # An installed package keeps its own folder: never move its data
                # to the path recorded in an older snapshot.
                folder = data_folder(record or snapshot_record or {})
                if folder is None or not str(folder):
                    raise _fail(f"{pkg_id}: the snapshot has data but no folder path")
                _mkdir(str(folder))
                op.set_phase("restoring", f"{pkg_id} → data")
                rc, text = await engine._rsync(
                    schedule, data_dir + "/", str(folder) + "/", op=op, detail=f"{pkg_id} → data"
                )
                if rc != 0:
                    raise _fail(f"{pkg_id}: data restore failed ({folder}): {text[-300:].strip()}")

            for volume in entry.get("volumes") or []:
                archive = os.path.join(base, "volumes", str(volume.get("file") or ""))
                if not volume.get("file") or not os.path.isfile(archive):
                    raise _fail(f"{pkg_id}: volume archive missing ({volume.get('file')})")
                op.set_phase("restoring", f"{pkg_id}: {volume.get('volume')}")
                await backup_docker.restore_volume(str(volume["volume"]), archive, op)

            missing_images = 0
            for image in entry.get("images") or []:
                archive = os.path.join(base, "images", str(image.get("file") or ""))
                if not image.get("file") or not os.path.isfile(archive):
                    missing_images += 1
                    continue
                op.set_phase("restoring", f"{pkg_id}: {image.get('tag')}")
                try:
                    await backup_docker.load_image(archive, op)
                except Exception:  # a missing image is recoverable, the data is not
                    missing_images += 1
                    logger.warning("Package restore %s: could not load %s", pkg_id, image.get("tag"), exc_info=True)
            if missing_images:
                logger.warning(
                    "Package restore %s: %d image(s) not restored — Packages → Update reinstalls them",
                    pkg_id,
                    missing_images,
                )

            record_added = False
            if record is None and snapshot_record is not None:
                if await asyncio.to_thread(_register_record, snapshot_record):
                    record_added = True
                    logger.info(
                        "Package restore: registered %s v%s (was not installed)",
                        pkg_id,
                        snapshot_record.get("version") or "?",
                    )
            elif record is not None:
                logger.info("Package restore %s: keeping the installed record (settings are not overwritten)", pkg_id)

            restored.append({"id": pkg_id, "record_added": record_added, "missing_images": missing_images})
    finally:
        await _start_restored(restored, op)

    core_report = _restore_core(gen_dir)
    return {"packages": restored, "core": core_report}


def _register_record(record: dict) -> bool:
    """Add a missing package record; False when it cannot be registered safely."""
    from backend.services import path_scope

    try:
        with path_scope.system_scope():
            packages_store.add_package(record)
    except Exception:
        logger.error("Package restore: could not register %s", record.get("id"), exc_info=True)
        return False
    return True


async def _start_restored(restored: list[dict], op) -> None:
    """Start every restored package that has a service (compose: `up -d`)."""
    from backend.services import package_installer

    for item in restored:
        pkg_id = item["id"]
        record = packages_store.get_package(pkg_id)
        if not record or runtime_of(record) == "files":
            continue
        op.set_phase("restoring", f"starting {pkg_id}")
        try:
            if runtime_of(record) == "venv":
                await package_runtime.start(pkg_id, record)
            else:
                await package_installer.compose_action(pkg_id, "start")
        except Exception:
            logger.error("Package restore: %s did not start", pkg_id, exc_info=True)
            _warn_restart(pkg_id)


def plan_sizes(schedule: dict) -> list[dict]:
    """Dry-run helper: what a run would copy, without touching the destination."""
    records, missing = select_records(schedule)
    if missing:
        logger.info("Dry run %s: packages not installed: %s", schedule.get("id"), ", ".join(missing))
    out = []
    for record in records:
        pkg_id = str(record["id"])
        out.append(
            {
                "id": pkg_id,
                "runtime": runtime_of(record),
                "data_dir": str(data_folder(record) or ""),
                "data_bytes": _folder_size(data_folder(record)),
            }
        )
    return out


__all__: list[Any] = [
    "APP_EXCLUDES",
    "CORE_FILE",
    "RECORD_FILE",
    "active_job_ids",
    "data_folder",
    "plan_sizes",
    "restore",
    "runtime_of",
    "select_records",
    "snapshot",
    "summary",
    "summary_sync",
]
