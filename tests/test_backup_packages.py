#!/usr/bin/env python3
"""Backup of installed EthOS packages (`type: "packages"`) — no Docker needed.

Docker is stubbed (project discovery, volume/image archives, stop/start) and the
package manager's start action is recorded, so the test covers the payload, the
quiesce order, the record rules and the merge-only core stores.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="ethos-bkp-pkg-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "backup-packages-test"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services import (  # noqa: E402
    backup_docker,
    backup_engine,
    backup_jobs,
    backup_layout,
    backup_packages,
    backup_proc,
    backup_store,
    packages_store,
)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


DATA_DIR = Path(os.environ["ETHOS_DATA_DIR"])
PKG = "demo-pkg"
COMPOSE_APP = DATA_DIR / "packages" / "apps" / PKG
DATA_FOLDER = TMP / "chosen-data" / PKG

FILE_VOLUME = TMP / "volume-demo.tar.gz"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


_write(COMPOSE_APP / "docker-compose.yml", "services:\n  demo:\n    image: demo:1\n")
_write(COMPOSE_APP / "docker-compose.override.yml", "services: {}\n")
_write(DATA_FOLDER / "settings.json", '{"theme": "dark"}\n')

RECORD = {
    "id": PKG,
    "name": "Demo",
    "version": "1.0.0",
    "runtime": "compose",
    "capabilities": ["compose"],
    "data": {"mount": "/config"},
    "data_dir": str(DATA_FOLDER),
    "ui": {"mode": "window", "port": 8099},
    "settings": [{"key": "admin_password", "env": "ADMIN_PASSWORD", "type": "password"}],
    "settings_values": {"admin_password": "super-secret"},
    "installed_at": "2026-11-01T00:00:00Z",
    "source": "https://example.test/index.json",
}

# ── docker stubs ────────────────────────────────────────────────────────────
CALLS = {"stop": [], "start": [], "archived": [], "restored": [], "loaded": [], "started_packages": []}
PROJECT = {
    "name": PKG,
    "working_dir": str(COMPOSE_APP),
    "containers": [f"ethos-{PKG}"],
    "volumes": [f"{PKG}_data"],
    "images": [{"tag": "demo:1", "id": "sha256:aa"}],
    "bind_configs": [],
}


async def _discover(source=None):
    return [dict(PROJECT)]


async def _stop(containers, op):
    CALLS["stop"].extend(containers)
    return list(containers)


async def _start(containers, op):
    CALLS["start"].extend(containers)
    return list(containers)


async def _archive_volume(volume, out_path, op):
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(b"fake-volume-archive")
    CALLS["archived"].append(volume)
    return {
        "volume": volume,
        "file": os.path.basename(out_path),
        "size": Path(out_path).stat().st_size,
        "sha256": "0" * 64,
    }


async def _restore_volume(volume, archive_path, op):
    CALLS["restored"].append(volume)


async def _save_image(tag, image_id, out_path, previous, op):
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(b"fake-image")
    return {"tag": tag, "file": os.path.basename(out_path), "size": 10, "reused": False}


async def _load_image(archive_path, op):
    CALLS["loaded"].append(os.path.basename(archive_path))


async def _compose_action(pkg_id, action):
    CALLS["started_packages"].append((pkg_id, action))
    return {"ok": True, "package": pkg_id, "action": action, "status": "running"}


backup_docker.discover_projects = _discover
backup_docker.stop_containers = _stop
backup_docker.start_containers = _start
backup_docker.archive_volume = _archive_volume
backup_docker.restore_volume = _restore_volume
backup_docker.link_or_save_image = _save_image
backup_docker.load_image = _load_image

from backend.services import package_installer  # noqa: E402

package_installer.compose_action = _compose_action


def schedule(destination: Path, **overrides) -> dict:
    raw = {
        "id": "pkgtest01",
        "name": "Package test",
        "type": "packages",
        "enabled": True,
        "cron": "0 3 * * *",
        "destination": str(destination),
        "options": {"packages": [PKG]},
        "retention": {"keep_last": 2, "keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0},
        "verify_after_run": "quick",
        "skip_if_missing": True,
        "remote": {"enabled": False},
    }
    raw.update(overrides)
    return backup_store.normalize_schedule(raw)


def run(coro):
    return asyncio.run(coro)


def op_for(sch, kind="backup"):
    return backup_proc.OperationHandle(f"op{kind}", kind, sch, "manual")


print("Schedule validation")
packages_store.add_package(dict(RECORD))
DEST = TMP / "backups"
DEST.mkdir(parents=True, exist_ok=True)
sch = schedule(DEST)
check("packages type accepted", backup_store.norm_type("packages") == "packages")
check(
    "schedule needs no source folder",
    backup_store.validate_schedule(sch) is None,
    str(backup_store.validate_schedule(sch)),
)
check(
    "target folder is stable",
    backup_store.backup_target(sch) == str(DEST / "packages" / "ethos-packages"),
    backup_store.backup_target(sch),
)
check("quiesce defaults on", backup_store.norm_options({}, "packages")["quiesce"] is True)
check("include_images defaults on", backup_store.norm_options({}, "packages")["include_images"] is True)
check(
    "destination in the package store is refused",
    "package store" in str(backup_store.validate_schedule(schedule(DATA_DIR / "packages" / "x"))),
)
check(
    "destination inside a package data folder is refused",
    "data folder" in str(backup_store.validate_schedule(schedule(DATA_FOLDER / "snap"))),
)
bad = schedule(DEST, options={"packages": ["../etc"]})
check("invalid package id refused", "Invalid package id" in str(backup_store.validate_schedule(bad)))
check("unknown type still refused", backup_store.norm_type("vm") == "")

print("Snapshot")
packages_store.save_sources(
    [{"url": "https://example.test/index.json", "name": "Test", "trust": "pinned", "key_id": "aa", "enabled": True}]
)
result = run(backup_engine.run_backup(sch, op_for(sch)))
check("backup succeeded", result.get("status") == "success", str(result.get("error")))
generation = str(result.get("generation") or "")
check("generation name published", bool(generation), str(result))
gen_dir = backup_layout.generation_path(sch, generation)
base = Path(gen_dir) / "packages" / PKG

check("app copied", (base / "app" / "docker-compose.yml").is_file())
check("generated override copied", (base / "app" / "docker-compose.override.yml").is_file())
check("data copied", (base / "data" / "settings.json").is_file())
check(
    "volume archived",
    (base / "volumes" / f"{PKG}_data.tar.gz").is_file(),
    str(list((base / "volumes").glob("*"))) if (base / "volumes").is_dir() else "no folder",
)
check("image archived", any((base / "images").glob("*.tar")), str(list((base / "images").glob("*"))))
record_snapshot = json.loads((base / "record.json").read_text(encoding="utf-8"))
check(
    "record snapshot keeps the settings password",
    record_snapshot.get("settings_values", {}).get("admin_password") == "super-secret",
    str(record_snapshot.get("settings_values")),
)
check(
    "record snapshot keeps the data folder",
    record_snapshot.get("data_dir") == str(DATA_FOLDER),
    str(record_snapshot.get("data_dir")),
)
core = json.loads((Path(gen_dir) / "packages" / "_core.json").read_text(encoding="utf-8"))
check("core stores captured", core["sources"] and isinstance(core["settings"], dict))
manifest = backup_layout.read_manifest(gen_dir)
check(
    "manifest lists the package",
    [entry["id"] for entry in manifest.get("packages") or []] == [PKG],
    str(manifest.get("packages")),
)
check("manifest is a packages generation", manifest.get("type") == "packages")
check(
    "quiesce stopped then started the container",
    CALLS["stop"] == [f"ethos-{PKG}"] and CALLS["start"] == [f"ethos-{PKG}"],
    f"{CALLS['stop']} / {CALLS['start']}",
)
listed = backup_layout.list_generations(sch)
check("generation summary counts packages", listed and listed[0].get("packages") == 1, str(listed[0] if listed else {}))

print("Sticky volumes for a stopped package")
PROJECT["containers"] = []
PROJECT["volumes"] = []
result2 = run(backup_engine.run_backup(sch, op_for(sch, "backup2")))
gen2_name = str(result2.get("generation") or "")
gen2 = backup_layout.generation_path(sch, gen2_name)
base2 = Path(gen2) / "packages" / PKG
print(
    "   generations:",
    [(g["generation"], g["status"]) for g in backup_layout.list_generations(sch)],
    "second status:",
    result2.get("status"),
    result2.get("error"),
)
check(
    "second snapshot reuses the previous volume list",
    (base2 / "volumes" / f"{PKG}_data.tar.gz").is_file(),
    str(result2.get("error")),
)
check("no containers, nothing to stop", CALLS["stop"] == [f"ethos-{PKG}"], str(CALLS["stop"]))
PROJECT["containers"] = [f"ethos-{PKG}"]
PROJECT["volumes"] = [f"{PKG}_data"]

print("Active install job blocks the run")
_real_list_jobs = backup_packages.package_jobs.list_jobs
backup_packages.package_jobs.list_jobs = lambda: [
    {"id": "job1", "kind": "install", "package_id": PKG, "status": "running"}
]
blocked = run(backup_engine.run_backup(sch, op_for(sch, "blocked")))
backup_packages.package_jobs.list_jobs = _real_list_jobs
check(
    "busy package fails the run with a hint",
    blocked.get("status") == "failed" and PKG in str(blocked.get("error")),
    str(blocked.get("error")),
)

print("Restore")
# Simulate a rebuilt NAS: the package record and its folders are gone.
shutil.rmtree(COMPOSE_APP)
shutil.rmtree(DATA_FOLDER)
packages_store.remove_package(PKG)
CALLS["started_packages"].clear()
restore_op = op_for(sch, "restore")
restored = run(
    backup_engine.run_restore(sch, gen2_name, mode="in_place", target=None, delete_extra=False, op=restore_op)
)
check("restore succeeded", restored.get("status") == "success", str(restored.get("error")))
check("app restored", (COMPOSE_APP / "docker-compose.yml").is_file())
check("data restored", (DATA_FOLDER / "settings.json").is_file())
record = packages_store.get_package(PKG)
check("missing record re-registered", bool(record), str(record))
check(
    "record keeps its settings",
    bool(record) and record.get("settings_values", {}).get("admin_password") == "super-secret",
    str(record and record.get("settings_values")),
)
check("package started after restore", (PKG, "start") in CALLS["started_packages"], str(CALLS["started_packages"]))
check("volume restored", f"{PKG}_data" in CALLS["restored"], str(CALLS["restored"]))
check("image loaded", any("demo" in name for name in CALLS["loaded"]), str(CALLS["loaded"]))
check(
    "restore report names the package",
    any(
        item.get("id") == PKG and item.get("record_added")
        for item in (restored.get("packages") or {}).get("packages") or []
    ),
    str(restored.get("packages")),
)

print("Restore keeps an installed record")
assert record is not None
packages_store.replace_package({**record, "settings_values": {"admin_password": "changed-later"}})
restored2 = run(
    backup_engine.run_restore(
        sch, gen2_name, mode="in_place", target=None, delete_extra=False, op=op_for(sch, "restore2")
    )
)
kept = packages_store.get_package(PKG) or {}
check("second restore succeeded", restored2.get("status") == "success", str(restored2.get("error")))
check(
    "existing record is not overwritten",
    kept.get("settings_values", {}).get("admin_password") == "changed-later",
    str(kept.get("settings_values")),
)

print("Dry run")
dry = run(backup_engine.run_dry_run(sch, op_for(sch, "dry")))
check("dry run lists the package", dry.get("status") == "success" and PKG in dry.get("detail", ""), str(dry))

print("Verify")
quick = run(backup_engine.verify_generation(sch, generation, deep=False, op=op_for(sch, "verify")))
check("quick verify of a packages generation", quick.get("status") in ("ok", "differs"), str(quick))
deep = run(backup_engine.verify_generation(sch, generation, deep=True, op=op_for(sch, "verify-deep")))
check("deep verify does not crash", deep.get("status") in ("ok", "differs"), str(deep))

print("One unreadable package does not kill the packages run")
BAD = "bad-pkg"
BAD_APP = DATA_DIR / "packages" / "apps" / BAD
BAD_DATA = TMP / "chosen-data" / BAD
_write(BAD_APP / "docker-compose.yml", "services:\n  bad:\n    image: bad:1\n")
_write(BAD_DATA / "settings.json", '{"x": 1}\n')
packages_store.add_package(
    {
        **RECORD,
        "id": BAD,
        "name": "Bad",
        "data_dir": str(BAD_DATA),
        "ui": {"mode": "window", "port": 8098},
    }
)
BAD_PROJECT = {**PROJECT, "name": BAD, "containers": [f"ethos-{BAD}"], "volumes": [], "images": []}
real_discover = backup_docker.discover_projects
real_copy_data = backup_packages._copy_data


async def _discover_both(source=None):
    return [dict(PROJECT), dict(BAD_PROJECT)]


async def _copy_data_flaky(engine, sch_, record, base, previous_generation, op):
    if record["id"] == BAD:
        raise backup_engine.BackupError(
            f"{BAD}: data copy failed: rsync exit 23: 1 path(s) unreadable by the ethos-nas "
            "service user: /tmp/data/.storage — grant it read access"
        )
    return await real_copy_data(engine, sch_, record, base, previous_generation, op)


backup_docker.discover_projects = _discover_both
backup_packages._copy_data = _copy_data_flaky
CALLS["stop"].clear()
CALLS["start"].clear()
try:
    multi = schedule(DEST, options={"packages": [PKG, BAD]}, id="pkgtest02")
    partial = run(backup_engine.run_backup(multi, op_for(multi, "backup-mixed")))
finally:
    backup_docker.discover_projects = real_discover
    backup_packages._copy_data = real_copy_data
check("run is a success with warnings", partial.get("status") == "success", str(partial.get("error")))
check(
    "warning names the skipped package",
    any(BAD in str(item) and ".storage" in str(item) for item in (partial.get("warnings") or [])),
    str(partial.get("warnings")),
)
mixed_gen = backup_layout.generation_path(multi, str(partial.get("generation") or ""))
mixed_manifest = backup_layout.read_manifest(mixed_gen)
listed_ids = [entry["id"] for entry in mixed_manifest.get("packages") or []]
check("readable package still captured", listed_ids == [PKG], str(listed_ids))
check(
    "failed package listed in the manifest",
    any(BAD in str(item) for item in mixed_manifest.get("failed") or []),
    str(mixed_manifest.get("failed")),
)
check(
    "failed package payload dropped",
    not (Path(mixed_gen) / "packages" / BAD).exists(),
    str(sorted(p.name for p in (Path(mixed_gen) / "packages").iterdir())),
)
check("core stores still written", (Path(mixed_gen) / "packages" / "_core.json").is_file())
check(
    "failed package service started again",
    f"ethos-{BAD}" in CALLS["start"],
    str(CALLS["start"]),
)
check(
    "good package still quiesced",
    f"ethos-{PKG}" in CALLS["stop"],
    str(CALLS["stop"]),
)
history_op = op_for(multi, "backup-mixed")
backup_jobs._record(history_op, multi, partial)  # noqa: SLF001 — history text for a partial run
latest = backup_store.load_history()
check(
    "history entry carries the warning text",
    bool(latest) and BAD in str(latest[0].get("error") or "") and "success" == str(latest[0].get("status")),
    str(latest[0] if latest else {}),
)

shutil.rmtree(TMP, ignore_errors=True)
failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
