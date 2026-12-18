#!/usr/bin/env python3
"""Package data-folder ownership regression tests (#173, no server, no Docker).

2026-12-18 incident: uninstalling a package with `remove_data=1` deleted an
admin's whole /mnt/SharedDrive/Drive (~64 GB of photos) because the package
record pointed at that folder and `uninstall()` rmtree'd it unconditionally.

These tests prove:
- a freshly picked data folder that holds files no EthOS package created is
  rejected (400 with the exact path),
- `ensure_data_dir` stamps the `.ethos-package-data` ownership marker and
  adopts recorded legacy folders without ever overwriting another package's
  marker,
- `uninstall(remove_data=1)` deletes only marked / empty / default-tree
  folders and keeps (with a job warning naming the path) everything else.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-data-safety-"))
# Never touch the live data directory: importing package_installer reads config.
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "***"
sys.path.insert(0, str(ROOT))

from backend.config import settings  # noqa: E402
from backend.routers import packages as packages_router  # noqa: E402
from backend.services import package_installer, package_jobs, packages_store  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def rejects(fn):
    try:
        fn()
        return False
    except PackageError:
        return True


DATA_ROOT = settings.DATA_DIR.resolve()
MARKER = package_installer.DATA_MARKER_NAME


def make_folder(name: str, files: dict | None = None, marker: str | None = None) -> Path:
    folder = DATA_ROOT / name
    folder.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {}).items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if marker:
        (folder / MARKER).write_text(f"{marker}\n", encoding="utf-8")
    return folder


print("Ownership marker and validate_data_dir")
fresh = DATA_ROOT / "fresh-pick"
check(
    "a non-existing folder is accepted (and not created)",
    package_installer.validate_data_dir("safety-a", str(fresh)) == fresh.resolve() and not fresh.exists(),
)

empty_folder = make_folder("empty-pick")
check(
    "an empty existing folder is accepted",
    package_installer.validate_data_dir("safety-b", str(empty_folder)) == empty_folder,
)

photos = make_folder("user-photos", {"Photos/IMG_0001.jpg": "jpeg-bytes", ".ethos.enc": "***"})
try:
    package_installer.validate_data_dir("safety-c", str(photos))
    check("a non-empty unmarked folder is rejected", False, "no PackageError raised")
except PackageError as exc:
    check(
        "a non-empty unmarked folder is rejected",
        exc.status == 400 and str(photos) in exc.detail,
        f"{exc.status} {exc.detail}",
    )

mine = make_folder("mine-pick", {"db.sqlite": "x"}, marker="safety-d")
check(
    "a folder marked with this package is accepted", package_installer.validate_data_dir("safety-d", str(mine)) == mine
)

theirs = make_folder("theirs-pick", {"db.sqlite": "x"}, marker="other-pkg")
try:
    package_installer.validate_data_dir("safety-e", str(theirs))
    check("a folder marked with another package is rejected", False, "no PackageError raised")
except PackageError as exc:
    check(
        "a folder marked with another package is rejected",
        exc.status == 400 and "other-pkg" in exc.detail,
        f"{exc.status} {exc.detail}",
    )

legacy = make_folder("legacy-pick", {"old.dat": "x"})
check(
    "recorded=True keeps legacy folders working (path checks only)",
    package_installer.validate_data_dir("safety-f", str(legacy), recorded=True) == legacy,
)
check(
    "recorded=True still rejects unsafe paths",
    rejects(lambda: package_installer.validate_data_dir("safety-f", "/etc/whatever", recorded=True)),
)

print("ensure_data_dir stamps and adopts")
stamped = DATA_ROOT / "stamped"
package_installer.ensure_data_dir(stamped, None, "safety-g")
check(
    "a created folder carries the ownership marker",
    (stamped / MARKER).read_text(encoding="utf-8").strip() == "safety-g",
)

adopted = make_folder("adopt-me", {"files.txt": "user data"})
package_installer.ensure_data_dir(adopted, None, "safety-h")
check(
    "an existing recorded folder is adopted (marker written)",
    (adopted / MARKER).read_text(encoding="utf-8").strip() == "safety-h" and (adopted / "files.txt").exists(),
)

protected = make_folder("protected", {"db.sqlite": "x"}, marker="other-pkg")
package_installer.ensure_data_dir(protected, None, "safety-i")
check(
    "another package's marker is never overwritten",
    (protected / MARKER).read_text(encoding="utf-8").strip() == "other-pkg",
)

print("Uninstall preview reports the exact data folder")
preview_pkg = "safety-preview"
preview_dir = make_folder("preview-drive", {"Photos/x.jpg": "bytes"})
packages_store.add_package(
    {
        "id": preview_pkg,
        "name": "Preview",
        "version": "1.0.0",
        "data": True,
        "data_dir": str(preview_dir),
    }
)
inventory = packages_router._data_inventory(preview_pkg)
check("uninstall preview lists the recorded data folder path", str(preview_dir) in inventory["paths"], str(inventory))
packages_store.remove_package(preview_pkg)


def add_record(pkg_id: str, data_dir: Path | None) -> dict:
    record = {"id": pkg_id, "name": pkg_id.title(), "version": "1.0.0", "data": True}
    if data_dir is not None:
        record["data_dir"] = str(data_dir)
    packages_store.add_package(record)
    return record


def run_uninstall(pkg_id: str) -> dict:
    job = package_jobs.create("uninstall", pkg_id)
    asyncio.run(package_installer.uninstall(pkg_id, job["id"], remove_data=True))
    return package_jobs.get(job["id"]) or {}


print("uninstall(remove_data=1) ownership gate")
# The incident scenario: an admin folder full of unrelated files must survive.
incident_dir = make_folder("SharedDrive-ish", {"Photos/a.jpg": "a", "private/.ethos.enc": "***"})
add_record("safety-legacy", incident_dir)
job = run_uninstall("safety-legacy")
log_text = "\n".join(job.get("log") or [])
check(
    "an unmarked non-empty folder survives remove_data=1",
    incident_dir.exists() and (incident_dir / "Photos" / "a.jpg").exists(),
)
check(
    "the uninstall job warns with the exact path",
    "kept data folder" in log_text and str(incident_dir) in log_text,
    log_text,
)
check("the uninstall itself completes", packages_store.get_package("safety-legacy") is None)

marked_dir = make_folder("marked-data", {"db.sqlite": "x"}, marker="safety-marked")
add_record("safety-marked", marked_dir)
run_uninstall("safety-marked")
check("a folder marked with this package is deleted", not marked_dir.exists())

empty_dir = make_folder("empty-data")
add_record("safety-empty", empty_dir)
run_uninstall("safety-empty")
check("an empty folder is deleted", not empty_dir.exists())

foreign_dir = make_folder("foreign-data", {"db.sqlite": "x"}, marker="someone-else")
add_record("safety-foreign", foreign_dir)
job = run_uninstall("safety-foreign")
log_text = "\n".join(job.get("log") or [])
check("another package's folder survives remove_data=1", foreign_dir.exists() and (foreign_dir / "db.sqlite").exists())
check(
    "the job explains the folder belongs to another package",
    "kept data folder" in log_text and "someone-else" in log_text,
    log_text,
)

# The EthOS-managed default tree keeps working as before (AC1: default działa jak dotąd).
default_dir = packages_store.data_dir("safety-default")
default_dir.mkdir(parents=True, exist_ok=True)
(default_dir / "state.json").write_text("{}", encoding="utf-8")
add_record("safety-default", None)  # no data_dir → the default tree
run_uninstall("safety-default")
check("the default <DATA_DIR>/packages/data/<id> folder is deleted like before", not default_dir.exists())

failed = [n for n, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
