"""Backup Manager v2 — rsync hardlink snapshots, Docker projects, verify, restore.

Design rules:
- Each run writes into `.tmp-<op_id>/` and is renamed to `snapshots/<timestamp>/`
  only after `manifest.json` is written. A killed run can never look complete.
- The previous complete generation is passed to `rsync --link-dest`, so
  unchanged files are hardlinks (cheap incrementals, several restore points).
- `--delete` is used inside a new snapshot only; older generations keep their
  hardlinks and remain intact.
- Docker volumes are tarred through throwaway alpine containers, images are
  re-hardlinked when their id did not change.
"""

import asyncio
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from typing import Optional

from backend.services import backup_docker, backup_layout, backup_packages, backup_remote
from backend.services import audit_service
from backend.services.notifications_service import emit_event
from backend.services.backup_docker import DockerUnavailable
from backend.services.backup_proc import OperationHandle, OpCancelled, run, run_streaming
from backend.services.backup_store import backup_target, now_iso, safe_name

logger = logging.getLogger("ethos-nas.services.backup_engine")

# One alert per schedule/volume state per process; cleared on a successful run.
_VOLUME_ALERTED: set[tuple[str, str]] = set()


def _apply_immutable(path: str) -> None:
    """Make a generation directory append-only/immutable via chattr +i."""
    if not shutil.which("chattr"):
        logger.warning("chattr not found — cannot enforce immutable on %s", path)
        return
    try:
        subprocess.run(["chattr", "-R", "+i", path], check=True, capture_output=True)
        logger.info("Backup %s: set immutable on %s", path, path)
    except subprocess.CalledProcessError as exc:
        logger.error("Backup: chattr failed for %s: %s", path, exc, exc_info=True)


DEFAULT_EXCLUDES = [
    ".ethos-partial",
    "lost+found",
    "#recycle",
    "@eaDir",
    ".Trash-*",
    ".snapshot",
    ".snapshots",
    ".gvfs",
    ".@Recycle",
]

_PERCENT_RE = re.compile(r"(\d{1,3})%")
_PROGRESS_BYTES_RE = re.compile(r"([\d,]+)\s+\d{1,3}%")
_TOTAL_SIZE_RE = re.compile(r"(?:total size|Total file size) is?\s*:?[= ]+([\d,]+)")
_TRANSFERRED_RE = re.compile(r"Total transferred file size:\s*([\d,]+)")
_FILES_RE = re.compile(r"Number of (?:regular )?files transferred:\s*([\d,]+)")
_ITEMIZE_RE = re.compile(r"^(?:\*deleting|[<>ch][fdLDS])")


# rsync prints the *reason* for a partial transfer (one line per unreadable path)
# before the stats block. Keeping only `text[-300:]` — the old behaviour — kept
# the stats and threw the reason away, so every failed night showed an error that
# started mid-word. These helpers keep the first errors and the offending paths.
_UNAUTHORISED_RE = re.compile(
    r'rsync: (?:\[[^\]]+\] )?(?:opendir|open|readlink|stat|lstat) "([^"]+)" failed: '
    r"(?:Permission denied|Operation not permitted)",
    re.IGNORECASE,
)
_RSYNC_ERROR_RE = re.compile(
    r"rsync:|rsync error:|file has vanished|failed:|denied|No space left|Input/output error|"
    r"Read-only file system|Too many open files",
    re.IGNORECASE,
)
_STATS_PREFIXES = ("sent ", "total size ", "Number of ", "Total ", "Literal ", "Matched ")


class BackupError(RuntimeError):
    """A backup/restore step failed with an operator-readable message."""


# ── rsync helpers ────────────────────────────────────────────────────────────


def _rsync_excludes(schedule: dict) -> list[str]:
    options = schedule.get("options") or {}
    patterns: list[str] = []
    if options.get("exclude_defaults", True):
        patterns.extend(DEFAULT_EXCLUDES)
    patterns.extend(str(p) for p in (options.get("exclude") or []) if str(p).strip())
    return patterns


def _problem_lines(text: str, limit: int = 8) -> list[str]:
    """The first `limit` error-bearing lines of rsync output (stats excluded)."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(_STATS_PREFIXES):
            continue
        if _RSYNC_ERROR_RE.search(line):
            lines.append(line[:400])
            if len(lines) >= limit:
                break
    return lines


def _unreadable_paths(text: str) -> list[str]:
    """Source paths rsync could not read, in the order rsync reported them."""
    paths: list[str] = []
    for match in _UNAUTHORISED_RE.finditer(text):
        path = match.group(1)
        if path not in paths:
            paths.append(path)
    return paths


def _rsync_failure_text(rc: int, text: str, *, label: str = "") -> str:
    """Short, actionable summary of a failed rsync (reason first, not the tail)."""
    unreadable = _unreadable_paths(text)
    problems = _problem_lines(text)
    if unreadable:
        shown = ", ".join(unreadable[:4]) + ("…" if len(unreadable) > 4 else "")
        detail = (
            f"{len(unreadable)} path(s) unreadable by the ethos-nas service user: {shown} — "
            "grant it read access (docs/service-user.md) or add them to the schedule's exclude list"
        )
    elif problems:
        detail = " · ".join(problems[:4])
    else:
        detail = text.strip()[-300:] or "no output"
    return f"{'rsync exit ' if not label else label + ': rsync exit '}{rc}: {detail}"[:700]


def _rsync_failure(schedule: dict, rc: int, text: str, *, label: str = "") -> str:
    """Log the full error lines for the event log and return the summary."""
    summary = _rsync_failure_text(rc, text, label=label)
    lines = _problem_lines(text, limit=40)
    logger.error(
        "Backup %s: %s failed (rsync exit %s)\n%s",
        schedule.get("id"),
        label or "copy",
        rc,
        "\n".join(lines) or text.strip()[-500:] or "no output",
    )
    return summary


def _parse_stats(text: str) -> dict:
    """Extract sizes/counts from `rsync --stats` output."""
    total = transferred = files = 0
    for line in text.splitlines():
        match = _TOTAL_SIZE_RE.search(line)
        if match:
            total = int(match.group(1).replace(",", ""))
        match = _TRANSFERRED_RE.search(line)
        if match:
            transferred = int(match.group(1).replace(",", ""))
        match = _FILES_RE.search(line)
        if match:
            files = int(match.group(1).replace(",", ""))
    return {"size_bytes": total, "bytes_copied": transferred, "files_total": files}


def _rsync_progress(op: OperationHandle):
    def _on_line(line: str) -> None:
        percent = _PERCENT_RE.search(line)
        if not percent:
            return
        done = _PROGRESS_BYTES_RE.search(line)
        op.set_progress(
            percent=int(percent.group(1)),
            bytes_done=int(done.group(1).replace(",", "")) if done else None,
        )

    return _on_line


async def _rsync(
    schedule: dict,
    source: str,
    dest: str,
    *,
    op: OperationHandle,
    link_dest: Optional[str] = None,
    delete: bool = False,
    dry_run: bool = False,
    detail: str = "",
    extra: Optional[list[str]] = None,
) -> tuple[int, str]:
    preserve_acls = bool((schedule.get("options") or {}).get("preserve_acls", True))

    def _args(acls: bool) -> list[str]:
        args = [
            "rsync",
            "-aHA" if acls else "-aH",
            "--numeric-ids",
            "-S",
            "--no-inc-recursive",
            "--partial-dir=.ethos-partial",
        ]
        if dry_run:
            args.append("-n")
        else:
            args.append("--info=progress2")
        args.append("--stats")
        if delete:
            args.append("--delete")
        if link_dest:
            args.append(f"--link-dest={link_dest}")
        for pattern in _rsync_excludes(schedule):
            args += ["--exclude", pattern]
        args += list(extra or [])
        args += [source, dest]
        return args

    op.set_phase("copying", detail or f"{os.path.basename(source.rstrip('/'))} → {dest}")
    rc, text = await run_streaming(_args(preserve_acls), op=op, on_line=_rsync_progress(op))
    if op.cancel_requested:
        raise OpCancelled("Cancelled by the operator")
    if rc in (23, 24) and preserve_acls and re.search(r"ACL|xattr", text, re.IGNORECASE):
        logger.warning("Backup %s: ACL copy failed, retrying without -A", schedule.get("id"))
        rc, text = await run_streaming(_args(False), op=op, on_line=_rsync_progress(op))
        if op.cancel_requested:
            raise OpCancelled("Cancelled by the operator")
    return rc, text


async def _rsync_verify(source: str, dest: str, *, deep: bool, schedule: dict) -> tuple[int, str]:
    args = ["rsync", "-rlptn", "--delete", "--itemize-changes", "--no-inc-recursive"]
    if deep:
        args.append("-c")
    for pattern in _rsync_excludes(schedule):
        args += ["--exclude", pattern]
    args += [source, dest]
    rc, out, err = await run(args, capture=True)
    return rc, (out + b"\n" + err).decode(errors="replace")


def _diff_count(text: str) -> int:
    count = 0
    for line in text.splitlines():
        if line.startswith("Number of") or line.startswith("sent ") or not line.strip():
            continue
        if _ITEMIZE_RE.match(line):
            count += 1
    return count


# ── generation helpers ───────────────────────────────────────────────────────


def _previous_generation(schedule: dict) -> Optional[dict]:
    return backup_layout.latest_generation(schedule, complete_only=True)


def _previous_dir(schedule: dict, previous: Optional[dict], *parts: str) -> Optional[str]:
    if not previous:
        return None
    path = os.path.join(backup_layout.generation_path(schedule, previous["generation"]), *parts)
    return path if os.path.isdir(path) else None


def _manifest_for(schedule: dict, generation: str, trigger: str) -> dict:
    return {
        "version": 2,
        "generation": generation,
        "schedule_id": schedule.get("id"),
        "schedule_name": schedule.get("name", ""),
        "type": schedule.get("type"),
        "trigger": trigger,
        "status": "incomplete",
        "source": schedule.get("source"),
        "destination": schedule.get("destination"),
        "target": backup_target(schedule),
        "created_at": now_iso(),
        "finished_at": "",
        "duration_seconds": None,
        "size_bytes": 0,
        "bytes_copied": 0,
        "files_total": 0,
        "rsync": {},
        "docker": None,
        "verify": {},
        "remote": {},
        "error": "",
    }


def _write(gen_dir: str, manifest: dict) -> None:
    backup_layout.write_manifest(gen_dir, manifest)


def _remove_dir(path: str) -> None:
    if not os.path.isdir(path):
        return
    try:
        shutil.rmtree(path)
        return
    except OSError:
        # rsync recreates an unreadable source directory with its restrictive
        # mode, which blocks rmtree of a workspace we own: open it up and retry.
        logger.warning("Backup workspace %s needs a chmod before removal", path, exc_info=True)
    for root, dirs, _files in os.walk(path):
        for name in dirs:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                logger.debug("Could not chmod %s", os.path.join(root, name), exc_info=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        logger.debug("Could not chmod workspace root %s", path, exc_info=True)
    shutil.rmtree(path, ignore_errors=True)
    if os.path.isdir(path):
        logger.error("Could not remove backup workspace %s", path)


# ── snapshots ────────────────────────────────────────────────────────────────


async def _snapshot_folder(schedule: dict, workspace: str, previous: Optional[dict], op: OperationHandle) -> dict:
    data_dir = os.path.join(workspace, "data")
    os.makedirs(data_dir, exist_ok=True)
    link_dest = _previous_dir(schedule, previous, "data")
    source = os.path.abspath(schedule["source"])
    if not os.path.isdir(source):
        raise BackupError(f"Source path not found: {source}")
    rc, text = await _rsync(
        schedule,
        source + "/",
        data_dir + "/",
        op=op,
        link_dest=link_dest,
        delete=True,
        detail=f"{os.path.basename(source)} → snapshot",
    )
    if rc != 0:
        raise BackupError(_rsync_failure(schedule, rc, text, label=os.path.basename(source)))
    stats = _parse_stats(text)
    return {"stats": stats, "docker": None, "warnings": []}


async def _snapshot_docker(
    schedule: dict, workspace: str, previous: Optional[dict], op: OperationHandle, include_images: Optional[bool] = None
) -> dict:
    options = schedule.get("options") or {}
    if include_images is None:
        include_images = bool(options.get("include_images", True))
    try:
        discovered = await backup_docker.discover_projects(schedule["source"])
    except DockerUnavailable as exc:
        raise BackupError(f"Docker is unavailable: {exc}") from exc
    projects, missing = backup_docker.pick_projects(schedule, discovered)
    if missing:
        logger.warning("Backup %s: selected projects not found: %s", schedule.get("id"), ", ".join(missing))
    if not projects:
        raise BackupError(f"No compose projects found under {schedule['source']}")

    previous_manifest = {}
    if previous:
        previous_manifest = backup_layout.read_manifest(backup_layout.generation_path(schedule, previous["generation"]))
    previous_projects = {
        project["name"]: project for project in ((previous_manifest.get("docker") or {}).get("projects") or [])
    }

    totals = {"size_bytes": 0, "bytes_copied": 0, "files_total": 0}
    entries = []
    failed: list[str] = []
    for project in projects:
        name = project["name"]
        try:
            result = await _snapshot_project(
                schedule, project, workspace, previous, previous_projects, options, include_images, op
            )
        except OpCancelled:
            raise
        except (BackupError, DockerUnavailable, OSError, RuntimeError) as exc:
            # One unreadable project must not throw away the whole run: v2 aborted
            # the entire schedule on the first bad project, so a single root-owned
            # folder produced a failed backup every night *and* no restore point.
            # RuntimeError covers docker export failures (save_image/archive_volume).
            # Record it, drop this project's partial payload and keep going.
            logger.error("Backup %s: compose project %s failed: %s", schedule.get("id"), name, exc)
            await asyncio.to_thread(shutil.rmtree, os.path.join(workspace, "projects", safe_name(name)), True)
            failed.append(str(exc))
            continue
        entries.append(result["entry"])
        for key in totals:
            totals[key] += result["stats"].get(key, 0)
    if not entries:
        raise BackupError(f"All {len(projects)} compose project(s) failed: " + "; ".join(failed[:5]))
    image_warnings = [str(item) for entry in entries for item in (entry.get("image_warnings") or [])]
    return {
        "stats": totals,
        "docker": {"projects": entries, "failed": failed},
        "warnings": [f"compose project skipped — {item}" for item in failed] + image_warnings,
    }


async def _snapshot_project(
    schedule: dict,
    project: dict,
    workspace: str,
    previous: Optional[dict],
    previous_projects: dict,
    options: dict,
    include_images: bool,
    op: OperationHandle,
) -> dict:
    """Snapshot one compose project. A failure here fails only this project."""
    name = project["name"]
    working_dir = (project.get("working_dir") or "").rstrip("/")
    if not working_dir or not os.path.isdir(working_dir):
        raise BackupError(f"Compose project {name}: folder not found ({working_dir or 'unknown'})")
    base = os.path.join(workspace, "projects", safe_name(name))
    config_dir = os.path.join(base, "config")
    os.makedirs(config_dir, exist_ok=True)

    op.set_phase("config", f"{name} → config")
    previous_config = _previous_dir(schedule, previous, "projects", safe_name(name), "config")
    rc, text = await _rsync(
        schedule,
        working_dir + "/",
        config_dir + "/",
        op=op,
        link_dest=previous_config,
        delete=True,
        detail=f"{name} → config",
    )
    if rc != 0:
        raise BackupError(f"{name}: config copy failed: {_rsync_failure(schedule, rc, text)}")
    stats = _parse_stats(text)

    volumes = []
    images = []
    image_warnings: list[str] = []
    stopped: list[str] = []
    try:
        if options.get("include_volumes", True) and project.get("volumes"):
            if options.get("quiesce"):
                stopped = await backup_docker.stop_containers(project["containers"], op)
            for volume in project["volumes"]:
                op.check()
                archive = os.path.join(base, "volumes", f"{safe_name(volume)}.tar.gz")
                op.set_phase("volumes", f"snapshotting {volume}")
                info = await backup_docker.archive_volume(volume, archive, op)
                volumes.append(info)
                stats["size_bytes"] += info["size"]
                stats["bytes_copied"] += info["size"]
        if include_images and project.get("images"):
            previous_images = {image["tag"]: image for image in (previous_projects.get(name, {}).get("images") or [])}
            for image in project["images"]:
                op.check()
                filename = safe_name(image["tag"].replace("/", "__")) + ".tar"
                archive = os.path.join(base, "images", filename)
                op.set_phase("images", f"saving {image['tag']}")
                try:
                    info = await backup_docker.link_or_save_image(
                        image["tag"], image.get("id") or "", archive, previous_images.get(image["tag"]), op
                    )
                except (RuntimeError, OSError) as exc:
                    # One broken image export (e.g. an untagged/dangling image the
                    # daemon refuses to save) must not take down the whole project —
                    # record a warning and keep the remaining images (#396).
                    logger.error(
                        "Backup %s: image %s of compose project %s failed: %s",
                        schedule.get("id"),
                        image["tag"],
                        name,
                        exc,
                    )
                    image_warnings.append(f"{name}: image {image['tag']} skipped — {exc}")
                    continue
                info["id"] = image.get("id") or info.get("id", "")
                images.append(info)
                if not info.get("reused"):
                    stats["size_bytes"] += info["size"]
                    stats["bytes_copied"] += info["size"]
    finally:
        if stopped:
            await backup_docker.start_containers(stopped, op)

    return {
        "entry": {
            "name": name,
            "working_dir": working_dir,
            "containers": project.get("containers") or [],
            "volumes": volumes,
            "images": images,
            "image_warnings": image_warnings,
        },
        "stats": stats,
    }


# ── retention ────────────────────────────────────────────────────────────────


def _generation_datetime(entry: dict) -> Optional[datetime]:
    value = entry.get("created_at") or ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        # intentional: fall back to parsing the generation directory name
        pass
    try:
        return datetime.strptime(entry.get("generation", ""), "%Y-%m-%dT%H-%M-%S")
    except ValueError:
        return None


def select_generations(generations: list[dict], retention: dict) -> set[str]:
    """GFS selection: newest + keep_last + newest per day/week/month."""
    ordered = sorted(generations, key=lambda g: g.get("created_at") or g.get("generation") or "", reverse=True)
    complete = [g for g in ordered if g.get("status") in ("complete", "legacy")]
    if not complete:
        return set()

    keep = {complete[0]["generation"]}
    keep_last = int(retention.get("keep_last") or 0)
    for entry in complete[:keep_last]:
        keep.add(entry["generation"])

    def add_buckets(key_fn, limit: int) -> None:
        if limit <= 0:
            return
        seen: set = set()
        added = 0
        for entry in complete:
            when = _generation_datetime(entry)
            if when is None:
                continue
            key = key_fn(when)
            if key in seen:
                continue
            seen.add(key)
            keep.add(entry["generation"])
            added += 1
            if added >= limit:
                return

    add_buckets(lambda d: d.date(), int(retention.get("keep_daily") or 0))
    add_buckets(lambda d: (d.isocalendar().year, d.isocalendar().week), int(retention.get("keep_weekly") or 0))
    add_buckets(lambda d: (d.year, d.month), int(retention.get("keep_monthly") or 0))

    native = [entry for entry in complete if not (entry.get("legacy") or entry.get("status") == "legacy")]
    if len(native) < 2:
        for entry in complete:
            if entry.get("legacy") or entry.get("status") == "legacy":
                keep.add(entry["generation"])
    return keep


def _prune(schedule: dict, keep: set[str]) -> list[str]:
    removed = []
    protect_enabled = bool((schedule.get("options") or {}).get("protect", False))
    for entry in backup_layout.list_generations(schedule):
        name = entry["generation"]
        if name in keep:
            continue
        # Skip protected generations
        if protect_enabled:
            logger.info("Backup %s: protect enabled — skipping prune of generation %s", schedule.get("id"), name)
            continue
        path = backup_layout.generation_path(schedule, name)
        try:
            shutil.rmtree(path)
            removed.append(name)
            logger.info("Backup %s: pruned generation %s", schedule.get("id"), name)
        except OSError:
            logger.error("Backup %s: could not prune %s", schedule.get("id"), path, exc_info=True)
    return removed


async def apply_retention(schedule: dict, keep_generation: str) -> list[str]:
    generations = backup_layout.list_generations(schedule)
    complete = [g for g in generations if g.get("status") in ("complete", "legacy")]
    if len(complete) <= 2:
        return []
    keep = select_generations(generations, schedule.get("retention") or {})
    keep.add(keep_generation)
    return await asyncio.to_thread(_prune, schedule, keep)


# ── verify ───────────────────────────────────────────────────────────────────


async def _verify_packages(gen_dir: str, manifest: dict, result: dict, *, deep: bool, schedule: dict) -> dict:
    """Verify a `packages` generation: app/data vs the live folders, archives when deep."""
    entries = [entry for entry in (manifest.get("packages") or []) if entry.get("id")]
    if not entries:
        return {**result, "status": "failed", "detail": "Manifest lists no packages"}
    from backend.services import packages_store

    diffs = 0
    for entry in entries:
        pkg_id = str(entry["id"])
        base = os.path.join(gen_dir, "packages", safe_name(pkg_id))
        app_dir = os.path.join(base, "app")
        live_app = str(packages_store.package_dir(pkg_id))
        if os.path.isdir(app_dir) and os.path.isdir(live_app):
            rc, text = await _rsync_verify(live_app + "/", app_dir + "/", deep=deep, schedule=schedule)
            if rc != 0:
                return {**result, "status": "failed", "detail": _rsync_failure_text(rc, text, label=pkg_id)}
            diffs += _diff_count(text)
        data_dir = os.path.join(base, "data")
        recorded = str(entry.get("data_dir") or "")
        if os.path.isdir(data_dir) and recorded and os.path.isdir(recorded):
            rc, text = await _rsync_verify(recorded + "/", data_dir + "/", deep=deep, schedule=schedule)
            if rc != 0:
                return {**result, "status": "failed", "detail": _rsync_failure_text(rc, text, label=pkg_id)}
            diffs += _diff_count(text)
        for archive in entry.get("volumes") or []:
            path = os.path.join(base, "volumes", str(archive.get("file") or ""))
            if not archive.get("file") or not os.path.isfile(path):
                diffs += 1
                continue
            if deep and not await backup_docker.verify_archive(path):
                diffs += 1
    result.update(
        {
            "diffs": diffs,
            "status": "ok" if diffs == 0 else "differs",
            "detail": "" if diffs == 0 else f"{diffs} difference(s) found",
        }
    )
    return result


async def verify_generation(schedule: dict, generation: str, *, deep: bool, op: OperationHandle) -> dict:
    op.set_phase("verify", f"{'deep' if deep else 'quick'} verify of {generation}")
    gen_dir = backup_layout.generation_path(schedule, generation)
    manifest = backup_layout.read_manifest(gen_dir)
    if not manifest or manifest.get("status") not in ("complete", "legacy"):
        return {
            "status": "failed",
            "mode": "deep" if deep else "quick",
            "checked_at": now_iso(),
            "diffs": 0,
            "detail": "Generation is incomplete or missing a manifest",
        }

    result = {"status": "ok", "mode": "deep" if deep else "quick", "checked_at": now_iso(), "diffs": 0, "detail": ""}

    if schedule.get("type") == "folder":
        data_dir = os.path.join(gen_dir, "data")
        if not os.path.isdir(data_dir):
            return {**result, "status": "failed", "detail": "Snapshot data folder is missing"}
        source = os.path.abspath(schedule["source"])
        if not os.path.isdir(source):
            return {**result, "status": "failed", "detail": f"Source is not available: {source}"}
        rc, text = await _rsync_verify(source + "/", data_dir + "/", deep=deep, schedule=schedule)
        if rc != 0:
            return {
                **result,
                "status": "failed",
                "detail": _rsync_failure_text(rc, text, label=os.path.basename(source)),
            }
        diffs = _diff_count(text)
        result.update(
            {
                "diffs": diffs,
                "status": "ok" if diffs == 0 else "differs",
                "detail": "" if diffs == 0 else f"{diffs} difference(s) found",
            }
        )
        return result

    if schedule.get("type") == "packages":
        return await _verify_packages(gen_dir, manifest, result, deep=deep, schedule=schedule)

    if schedule.get("type") == "vm":
        disks_dir = os.path.join(gen_dir, "disks")
        if not os.path.isdir(disks_dir):
            return {**result, "status": "failed", "detail": "VM disks directory missing"}
        vm_id = schedule.get("options", {}).get("vm_id")
        if not vm_id:
            return {**result, "status": "failed", "detail": "VM schedule missing options.vm_id"}
        disk_path = os.path.join(disks_dir, f"{safe_name(vm_id)}.qcow2")
        if not os.path.isfile(disk_path):
            return {**result, "status": "failed", "detail": f"VM disk backup file missing for {vm_id}"}
        if deep:
            try:
                with open(disk_path, "rb") as f:
                    f.read(1)
            except Exception:
                return {**result, "status": "failed", "detail": "VM disk backup file unreadable"}
        result["status"] = "ok"
        return result

    projects = (manifest.get("docker") or {}).get("projects") or []
    if not projects:
        return {**result, "status": "failed", "detail": "Manifest lists no compose projects"}
    diffs = 0
    for project in projects:
        name = project.get("name") or "project"
        working_dir = (project.get("working_dir") or "").rstrip("/")
        config_dir = os.path.join(gen_dir, "projects", safe_name(name), "config")
        if working_dir and os.path.isdir(working_dir) and os.path.isdir(config_dir):
            rc, text = await _rsync_verify(working_dir + "/", config_dir + "/", deep=deep, schedule=schedule)
            if rc != 0:
                return {**result, "status": "failed", "detail": _rsync_failure_text(rc, text, label=name)}
            diffs += _diff_count(text)
        for archive in (project.get("volumes") or []) + (project.get("images") or []):
            path = os.path.join(
                gen_dir,
                "projects",
                safe_name(name),
                "volumes" if archive in (project.get("volumes") or []) else "images",
                archive.get("file") or "",
            )
            if not archive.get("file") or not os.path.isfile(path):
                diffs += 1
                continue
            if deep and not await backup_docker.verify_archive(path):
                diffs += 1
    result.update(
        {
            "diffs": diffs,
            "status": "ok" if diffs == 0 else "differs",
            "detail": "" if diffs == 0 else f"{diffs} difference(s) found",
        }
    )
    return result


# ── remote ───────────────────────────────────────────────────────────────────


def _payload_dir(schedule: dict, gen_dir: str) -> str:
    btype = schedule.get("type")
    if btype == "folder":
        return os.path.join(gen_dir, "data")
    if btype == "packages":
        return os.path.join(gen_dir, "packages")
    if btype == "vm":
        return os.path.join(gen_dir, "disks")
    return os.path.join(gen_dir, "projects")


# ── backup ───────────────────────────────────────────────────────────────────


def _skip_result(schedule: dict, message: str, started: float) -> dict:
    logger.warning("Backup %s skipped: %s", schedule.get("id"), message)
    return {
        "status": "skipped",
        "error": message,
        "generation": None,
        "bytes_total": 0,
        "bytes_copied": 0,
        "files_total": 0,
        "duration_seconds": round(time.time() - started, 1),
        "remote": {},
    }


def _notify_volume_skip(schedule: dict, code: str, message: str) -> None:
    key = (str(schedule.get("id") or ""), code)
    if key in _VOLUME_ALERTED:
        return
    _VOLUME_ALERTED.add(key)
    name = str(schedule.get("name") or schedule.get("id") or "Backup")
    try:
        emit_event(
            "warning",
            "Backup skipped — disk not connected",
            f"Backup '{name}' was skipped: {message}",
            source="backup",
            dedupe_key=f"backup-{key[0]}-{code}",
        )
    except Exception:
        logger.error("Could not publish volume-unavailable alert for backup %s", key[0], exc_info=True)


async def run_backup(schedule: dict, op: OperationHandle) -> dict:
    started = time.time()
    op.set_phase("preflight", "checking source and destination")
    try:
        pre = await asyncio.to_thread(backup_layout.preflight, schedule)
        if pre["skip"]:
            result = _skip_result(schedule, pre["error"], started)
            code = str(pre.get("code") or "")
            if code:
                result["code"] = code
                _notify_volume_skip(schedule, code, pre["error"])
            return result
        _VOLUME_ALERTED.discard((str(schedule.get("id") or ""), "volume_unmounted"))
        _VOLUME_ALERTED.discard((str(schedule.get("id") or ""), "volume_mismatch"))
        if not pre["ok"]:
            raise BackupError(pre["error"])

        layout = await asyncio.to_thread(backup_layout.ensure_layout, schedule)
        if not layout["ok"]:
            raise BackupError(f"Could not prepare the destination: {layout['error']}")

        previous = await asyncio.to_thread(_previous_generation, schedule)
        generation = await asyncio.to_thread(backup_layout.unique_generation_name, schedule)
        workspace = backup_layout.workspace_path(schedule, op.op_id)
        if os.path.isdir(workspace):
            await asyncio.to_thread(shutil.rmtree, workspace, True)
        os.makedirs(workspace, exist_ok=True)
        warnings: list[str] = []

        try:
            if schedule.get("type") == "docker-compose":
                snapshot = await _snapshot_docker(schedule, workspace, previous, op)
            elif schedule.get("type") == "packages":
                snapshot = await backup_packages.snapshot(schedule, workspace, previous, op)
            elif schedule.get("type") == "vm":
                from backend.services import backup_vm

                snapshot = await backup_vm.snapshot_vm(schedule, workspace, previous, op)
                # Wrap vm snapshot into generic stats shape
                snapshot = {"stats": snapshot.get("stats", {}), "vm": snapshot}
            else:
                snapshot = await _snapshot_folder(schedule, workspace, previous, op)
            op.check()
            stats = snapshot.get("stats") or {}
            warnings = [str(item) for item in (snapshot.get("warnings") or []) if str(item).strip()]
            manifest = _manifest_for(schedule, generation, op.trigger)
            manifest.update(
                {
                    "status": "complete",
                    "finished_at": now_iso(),
                    "duration_seconds": round(time.time() - started, 1),
                    "size_bytes": stats.get("size_bytes", 0),
                    "bytes_copied": stats.get("bytes_copied", 0),
                    "files_total": stats.get("files_total", 0),
                    "rsync": stats,
                    "docker": snapshot.get("docker"),
                    "packages": snapshot.get("packages"),
                    "warnings": warnings,
                }
            )
            if snapshot.get("failed"):
                manifest["failed"] = list(snapshot["failed"])
            await asyncio.to_thread(_write, workspace, manifest)

            op.set_phase("finalize", f"publishing {generation}")
            final_dir = backup_layout.generation_path(schedule, generation)
            await asyncio.to_thread(os.replace, workspace, final_dir)
            op.generation = generation
            # Apply immutable flag if protect enabled
            if bool((schedule.get("options") or {}).get("protect", False)):
                await asyncio.to_thread(_apply_immutable, final_dir)
                manifest["protect"] = True
        except BaseException:
            _remove_dir(workspace)
            raise

        verify_result = {}
        if schedule.get("verify_after_run") == "quick":
            try:
                verify_result = await verify_generation(schedule, generation, deep=False, op=op)
            except OpCancelled:
                raise
            except Exception:
                logger.error("Backup %s: post-run verify failed", schedule.get("id"), exc_info=True)
        manifest["verify"] = verify_result
        await asyncio.to_thread(_write, final_dir, manifest)

        pruned = []
        try:
            pruned = await apply_retention(schedule, generation)
        except Exception:
            logger.error("Backup %s: retention failed", schedule.get("id"), exc_info=True)

        remote_result = {}
        if (schedule.get("remote") or {}).get("enabled"):
            try:
                remote_result = await backup_remote.replicate(
                    _payload_dir(schedule, final_dir), schedule["remote"], generation, op
                )
            except OpCancelled:
                raise
            except Exception as exc:
                logger.error("Backup %s: remote replication failed", schedule.get("id"), exc_info=True)
                remote_result = {"status": "failed", "detail": str(exc)[-300:]}
        manifest["remote"] = remote_result
        await asyncio.to_thread(_write, final_dir, manifest)

        return {
            "status": "success",
            "error": "",
            "generation": generation,
            "bytes_total": stats.get("size_bytes", 0),
            "bytes_copied": stats.get("bytes_copied", 0),
            "files_total": stats.get("files_total", 0),
            "duration_seconds": round(time.time() - started, 1),
            "verified": verify_result,
            "pruned": pruned,
            "remote": remote_result,
            "warnings": warnings,
        }
    except OpCancelled as exc:
        return {
            "status": "cancelled",
            "error": str(exc),
            "generation": None,
            "bytes_total": 0,
            "bytes_copied": 0,
            "files_total": 0,
            "duration_seconds": round(time.time() - started, 1),
            "remote": {},
        }
    except BackupError as exc:
        if op.cancel_requested:
            return {
                "status": "cancelled",
                "error": "Cancelled by the operator",
                "generation": None,
                "bytes_total": 0,
                "bytes_copied": 0,
                "files_total": 0,
                "duration_seconds": round(time.time() - started, 1),
                "remote": {},
            }
        return {
            "status": "failed",
            "error": str(exc),
            "generation": None,
            "bytes_total": 0,
            "bytes_copied": 0,
            "files_total": 0,
            "duration_seconds": round(time.time() - started, 1),
            "remote": {},
        }
    except Exception as exc:
        logger.error("Backup %s crashed", schedule.get("id"), exc_info=True)
        return {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "generation": None,
            "bytes_total": 0,
            "bytes_copied": 0,
            "files_total": 0,
            "duration_seconds": round(time.time() - started, 1),
            "remote": {},
        }


# ── pre-restore snapshot + restore ──────────────────────────────────────────


async def _create_pre_restore(schedule: dict, op: OperationHandle) -> Optional[str]:
    """Snapshot the live state before an in-place restore; abort on failure."""
    source = os.path.abspath(schedule.get("source") or "")
    if not os.path.isdir(source):
        logger.info("Restore %s: source missing — skipping the pre-restore snapshot", schedule.get("id"))
        return None
    workspace = backup_layout.workspace_path(schedule, f"{op.op_id}-pre")
    if os.path.isdir(workspace):
        await asyncio.to_thread(shutil.rmtree, workspace, True)
    os.makedirs(workspace, exist_ok=True)
    previous = _previous_generation(schedule)
    try:
        if schedule.get("type") == "docker-compose":
            snapshot = await _snapshot_docker(schedule, workspace, previous, op, include_images=False)
        elif schedule.get("type") == "packages":
            snapshot = await backup_packages.snapshot(schedule, workspace, previous, op, allow_empty=True)
        else:
            snapshot = await _snapshot_folder(schedule, workspace, previous, op)
        stats = snapshot.get("stats") or {}
        generation = await asyncio.to_thread(backup_layout.unique_generation_name, schedule)
        manifest = _manifest_for(schedule, generation, "pre-restore")
        manifest.update(
            {
                "status": "complete",
                "finished_at": now_iso(),
                "size_bytes": stats.get("size_bytes", 0),
                "bytes_copied": stats.get("bytes_copied", 0),
                "files_total": stats.get("files_total", 0),
                "rsync": stats,
                "docker": snapshot.get("docker"),
                "packages": snapshot.get("packages"),
                "note": "Automatic snapshot taken before an in-place restore.",
            }
        )
        await asyncio.to_thread(_write, workspace, manifest)
        final_dir = backup_layout.generation_path(schedule, generation)
        await asyncio.to_thread(os.replace, workspace, final_dir)
        logger.info("Restore %s: pre-restore generation %s", schedule.get("id"), generation)
        return generation
    except BaseException:
        _remove_dir(workspace)
        raise


async def _restore_docker(schedule: dict, gen_dir: str, manifest: dict, delete_extra: bool, op: OperationHandle) -> int:
    projects = (manifest.get("docker") or {}).get("projects") or []
    if not projects:
        raise BackupError("This generation contains no compose projects")
    try:
        discovered = await backup_docker.discover_projects(schedule.get("source"))
    except DockerUnavailable as exc:
        raise BackupError(f"Docker is unavailable: {exc}") from exc
    live = {project["name"]: project for project in discovered}

    stopped: list[str] = []
    for project in projects:
        containers = (live.get(project["name"]) or {}).get("containers") or []
        stopped.extend(await backup_docker.stop_containers(containers, op))

    total = 0
    try:
        for project in projects:
            name = project.get("name") or "project"
            working_dir = (project.get("working_dir") or "").rstrip("/")
            if not working_dir:
                raise BackupError(f"Project {name}: no working folder in the manifest")
            config_dir = os.path.join(gen_dir, "projects", safe_name(name), "config")
            if os.path.isdir(config_dir):
                os.makedirs(working_dir, exist_ok=True)
                rc, text = await _rsync(
                    schedule, config_dir + "/", working_dir + "/", op=op, delete=delete_extra, detail=f"{name} → config"
                )
                if rc != 0:
                    raise BackupError(f"{name}: config restore failed: {_rsync_failure(schedule, rc, text)}")
            for volume in project.get("volumes") or []:
                archive = os.path.join(gen_dir, "projects", safe_name(name), "volumes", volume.get("file") or "")
                if not volume.get("file") or not os.path.isfile(archive):
                    raise BackupError(f"{name}: volume archive missing ({volume.get('file')})")
                op.set_phase("restoring", f"volume {volume.get('volume')}")
                await backup_docker.restore_volume(volume["volume"], archive, op)
            for image in project.get("images") or []:
                archive = os.path.join(gen_dir, "projects", safe_name(name), "images", image.get("file") or "")
                if not image.get("file") or not os.path.isfile(archive):
                    raise BackupError(f"{name}: image archive missing ({image.get('file')})")
                op.set_phase("restoring", f"image {image.get('tag')}")
                await backup_docker.load_image(archive, op)
    finally:
        if stopped:
            await backup_docker.start_containers(stopped, op)
    return total


async def run_restore(
    schedule: dict,
    generation: Optional[str],
    *,
    mode: str,
    target: Optional[str],
    delete_extra: bool,
    op: OperationHandle,
) -> dict:
    started = time.time()
    try:
        op.set_phase("preflight", "checking the destination")
        pre = await asyncio.to_thread(backup_layout.preflight, schedule)
        if not pre["ok"]:
            raise BackupError(pre["error"] or "Destination is not available")
        layout = await asyncio.to_thread(backup_layout.ensure_layout, schedule)
        if not layout["ok"]:
            raise BackupError(f"Could not read the backup folder: {layout['error']}")

        generations = backup_layout.list_generations(schedule)
        if not generation or generation == "latest":
            entry = next((g for g in generations if g.get("status") in ("complete", "legacy")), None)
        else:
            entry = next((g for g in generations if g["generation"] == generation), None)
        if entry is None or entry.get("status") not in ("complete", "legacy"):
            raise BackupError("Generation not found or incomplete")

        gen_dir = backup_layout.generation_path(schedule, entry["generation"])
        manifest = backup_layout.read_manifest(gen_dir)
        payload = _payload_dir(schedule, gen_dir)
        if not os.path.isdir(payload):
            raise BackupError("This generation has no restorable data")

        bytes_total = 0
        if mode == "to_folder":
            if not target:
                raise BackupError("Choose a target folder for the restore")
            destination = os.path.realpath(os.path.abspath(os.path.expanduser(target)))
            if os.path.commonpath([destination, gen_dir]) == gen_dir:
                raise BackupError("The restore target cannot be inside the snapshot")
            if os.path.exists(destination) and not os.path.isdir(destination):
                raise BackupError(f"Restore target is not a folder: {destination}")
            os.makedirs(destination, exist_ok=True)
            op.set_phase("restoring", f"snapshot → {destination}")
            rc, text = await _rsync(
                schedule,
                payload + "/",
                destination + "/",
                op=op,
                delete=delete_extra,
                detail=f"{entry['generation']} → restore",
            )
            if rc != 0:
                raise BackupError(_rsync_failure(schedule, rc, text, label="restore"))
            bytes_total = _parse_stats(text).get("size_bytes", 0)
            audit_service.record(
                action="backup_restore",
                user="admin",
                target=f"{schedule.get('id')}/{entry['generation']}",
                detail=f"Restored generation {entry['generation']} to folder {destination} ({bytes_total} bytes)",
            )
            return {
                "status": "success",
                "error": "",
                "generation": entry["generation"],
                "bytes_total": bytes_total,
                "duration_seconds": round(time.time() - started, 1),
            }

        pre_generation = await _create_pre_restore(schedule, op)
        packages_report = None
        if schedule.get("type") == "docker-compose":
            bytes_total = await _restore_docker(schedule, gen_dir, manifest, delete_extra, op)
        elif schedule.get("type") == "packages":
            packages_report = await backup_packages.restore(schedule, gen_dir, manifest, op)
            bytes_total = sum(int(entry.get("data_bytes") or 0) for entry in (manifest.get("packages") or []))
        elif schedule.get("type") == "vm":
            from backend.services import backup_vm

            await backup_vm.restore_vm(schedule, gen_dir, op)
            bytes_total = 0
        else:
            source = os.path.abspath(schedule["source"])
            os.makedirs(source, exist_ok=True)
            op.set_phase("restoring", f"{entry['generation']} → {source}")
            rc, text = await _rsync(
                schedule,
                os.path.join(gen_dir, "data") + "/",
                source + "/",
                op=op,
                delete=delete_extra,
                detail="snapshot → source",
            )
            if rc != 0:
                raise BackupError(_rsync_failure(schedule, rc, text, label="restore"))
            bytes_total = _parse_stats(text).get("size_bytes", 0)
        audit_service.record(
            action="backup_restore",
            user="admin",
            target=f"{schedule.get('id')}/{entry['generation']}",
            detail=f"Restored generation {entry['generation']} ({bytes_total} bytes)",
        )
        return {
            "status": "success",
            "error": "",
            "generation": entry["generation"],
            "pre_restore_generation": pre_generation,
            "bytes_total": bytes_total,
            "packages": packages_report,
            "duration_seconds": round(time.time() - started, 1),
        }
    except OpCancelled as exc:
        return {
            "status": "cancelled",
            "error": str(exc),
            "generation": None,
            "bytes_total": 0,
            "duration_seconds": round(time.time() - started, 1),
        }
    except BackupError as exc:
        if op.cancel_requested:
            return {
                "status": "cancelled",
                "error": "Cancelled by the operator",
                "generation": None,
                "bytes_total": 0,
                "duration_seconds": round(time.time() - started, 1),
            }
        return {
            "status": "failed",
            "error": str(exc),
            "generation": None,
            "bytes_total": 0,
            "duration_seconds": round(time.time() - started, 1),
        }
    except Exception as exc:
        logger.error("Restore %s crashed", schedule.get("id"), exc_info=True)
        return {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "generation": None,
            "bytes_total": 0,
            "duration_seconds": round(time.time() - started, 1),
        }


# ── dry run ─────────────────────────────────────────────────────────────────


async def run_dry_run(schedule: dict, op: OperationHandle) -> dict:
    started = time.time()
    try:
        pre = await asyncio.to_thread(backup_layout.preflight, schedule)
        if not pre["ok"]:
            return {
                "status": "skipped" if pre["skip"] else "failed",
                "error": pre["error"],
                "detail": pre["error"],
                "duration_seconds": round(time.time() - started, 1),
            }
        await asyncio.to_thread(backup_layout.ensure_layout, schedule)
        previous = _previous_generation(schedule)
        details: list[str] = []
        changes = 0
        if schedule.get("type") == "folder":
            workspace = backup_layout.workspace_path(schedule, f"{op.op_id}-dry")
            data_dir = os.path.join(workspace, "data")
            os.makedirs(data_dir, exist_ok=True)
            try:
                link = _previous_dir(schedule, previous, "data")
                rc, text = await _rsync(
                    schedule,
                    os.path.abspath(schedule["source"]) + "/",
                    data_dir + "/",
                    op=op,
                    link_dest=link,
                    delete=True,
                    dry_run=True,
                    detail="dry run",
                )
                if rc != 0:
                    raise BackupError(_rsync_failure(schedule, rc, text, label="dry run"))
                changes = _diff_count(text)
                details.append(f"{changes} file(s) would change")
            finally:
                await asyncio.to_thread(_remove_dir, workspace)
        elif schedule.get("type") == "packages":
            plan = await backup_packages.summary((schedule.get("options") or {}).get("packages"))
            if not plan:
                raise BackupError("No installed package matches this schedule")
            for item in plan:
                gigabytes = (item.get("data_bytes") or 0) / 1024**3
                details.append(
                    f"{item['id']}: {len(item.get('volumes') or [])} volume(s), "
                    f"{len(item.get('images') or [])} image(s), data {gigabytes:.2f} GB"
                )
        else:
            discovered = await backup_docker.discover_projects(schedule["source"])
            projects, missing = backup_docker.pick_projects(schedule, discovered)
            if missing:
                details.append(f"missing projects: {', '.join(missing)}")
            if not projects:
                raise BackupError(f"No compose projects found under {schedule['source']}")
            for project in projects:
                details.append(
                    f"{project['name']}: {len(project.get('volumes') or [])} volume(s), "
                    f"{len(project.get('images') or [])} image(s), "
                    f"{len(project.get('containers') or [])} container(s)"
                )
        return {
            "status": "success",
            "error": "",
            "changes": changes,
            "detail": " · ".join(details),
            "duration_seconds": round(time.time() - started, 1),
        }
    except OpCancelled as exc:
        return {
            "status": "cancelled",
            "error": str(exc),
            "detail": str(exc),
            "duration_seconds": round(time.time() - started, 1),
        }
    except BackupError as exc:
        if op.cancel_requested:
            return {
                "status": "cancelled",
                "error": "Cancelled by the operator",
                "detail": "Cancelled",
                "duration_seconds": round(time.time() - started, 1),
            }
        return {
            "status": "failed",
            "error": str(exc),
            "detail": str(exc),
            "duration_seconds": round(time.time() - started, 1),
        }
    except Exception as exc:
        logger.error("Dry run %s crashed", schedule.get("id"), exc_info=True)
        return {
            "status": "failed",
            "error": str(exc),
            "detail": str(exc),
            "duration_seconds": round(time.time() - started, 1),
        }
