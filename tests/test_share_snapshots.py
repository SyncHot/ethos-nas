#!/usr/bin/env python3
"""Regression tests for point-in-time share snapshots (ethos-os-release#59).

Covers the share snapshot service (hardlink + btrfs backends, restore,
retention, schedule store) and the admin-only API surface
(/api/snapshots*). The shared roots are repointed at a temp tree — same
pattern as test_storage_quota.py.

Run:  .venv/bin/python tests/test_share_snapshots.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-share-snap-data-"))
SHARE_ROOT = Path(tempfile.mkdtemp(prefix="ethos-share-snap-share-"))
SECRET = "share-snapshots-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.services import path_scope, share_snapshots, storage_quota  # noqa: E402

ADMIN = "snapadmin"
SHARE_ROOT = SHARE_ROOT.resolve()
PHOTOS = SHARE_ROOT / "photos"
(PHOTOS / "sub").mkdir(parents=True)
(PHOTOS / "a.txt").write_text("alpha")
(PHOTOS / "sub" / "b.txt").write_text("beta")
KEY = f"{SHARE_ROOT.name}/photos"

_original_shared_roots = path_scope.SHARED_ROOTS
path_scope.SHARED_ROOTS = (str(SHARE_ROOT),)

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str = ADMIN) -> str:
    return _create_token("1", username, role)


def main() -> int:
    client = TestClient(app, raise_server_exceptions=False)
    admin = {"Authorization": f"Bearer {_token('admin')}"}
    plain = {"Authorization": f"Bearer {_token('user', 'snapplain')}"}

    try:

        def _age(snapshot_id: str, seconds: int) -> None:
            """Backdate one snapshot so retention ordering is deterministic."""

            def _mutate(data: dict) -> bool:
                for entry in data.get("snapshots", []):
                    if entry.get("id") == snapshot_id:
                        entry["epoch"] = int(time.time()) - seconds
                return True

            share_snapshots._store().update(_mutate)

        # ── authZ: every endpoint is admin-only (no per-route regex gaps) ──
        response = client.get("/api/snapshots")
        check("unauthenticated listing refused", response.status_code == 401, str(response.status_code))
        response = client.get("/api/snapshots", headers=plain)
        check("non-admin listing refused (403)", response.status_code == 403, str(response.status_code))
        response = client.post("/api/snapshots", headers=plain, json={"key": KEY})
        check("non-admin create refused (403)", response.status_code == 403, str(response.status_code))
        response = client.put(
            "/api/snapshots/schedule",
            headers=plain,
            json={"enabled": True, "cron": "* * * * *", "keep_count": 1, "keep_days": 0},
        )
        check("non-admin schedule update refused (403)", response.status_code == 403, str(response.status_code))

        # ── create (hardlink backend on a non-btrfs tree) ────────────────
        response = client.post("/api/snapshots", headers=admin, json={"key": KEY, "note": "test"})
        check("admin creates a snapshot", response.status_code == 200, f"{response.status_code} {response.text[:160]}")
        snap = (response.json() or {}).get("snapshot") or {}
        sid = str(snap.get("id") or "")
        check("backend is hardlink off btrfs", snap.get("backend") == "hardlink", str(snap.get("backend")))
        check("snapshot counted both files", snap.get("file_count") == 2, str(snap.get("file_count")))
        check("snapshot size > 0", (snap.get("size_bytes") or 0) > 0, str(snap.get("size_bytes")))
        check("snapshot tree exists on disk", os.path.isdir(snap.get("snapshot_path", "")))

        response = client.post("/api/snapshots", headers=admin, json={"key": f"{SHARE_ROOT.name}/ghost"})
        check("unknown share key → 404", response.status_code == 404, str(response.status_code))

        # ── unwritable share surfaces a clean 403 (service-user rule) ────
        locked = SHARE_ROOT / "locked"
        locked.mkdir(exist_ok=True)
        os.chmod(locked, 0o555)
        try:
            response = client.post("/api/snapshots", headers=admin, json={"key": f"{SHARE_ROOT.name}/locked"})
            check(
                "unwritable share → 403 with detail",
                response.status_code == 403 and "cannot write" in (response.json().get("detail") or "").lower(),
                f"{response.status_code} {response.text[:160]}",
            )
        finally:
            os.chmod(locked, 0o755)
            shutil.rmtree(locked, ignore_errors=True)

        # ── listing carries size + retention context ─────────────────────
        response = client.get("/api/snapshots", headers=admin)
        body = response.json() or {}
        listed = body.get("snapshots") or []
        check("listing shows the snapshot", any(s.get("id") == sid for s in listed), str(listed)[:120])
        check(
            "listing entry has size + exists",
            any(s.get("id") == sid and s.get("exists") is True and "size_bytes" in s for s in listed),
        )
        schedule = body.get("schedule") or {}
        check(
            "default schedule returned",
            schedule.get("cron") == "0 3 * * *" and schedule.get("enabled") is False,
            str(schedule),
        )

        # ── restore: deletion recovery with explicit confirm ─────────────
        os.remove(PHOTOS / "a.txt")
        response = client.post(f"/api/snapshots/{sid}/restore", headers=admin, json={"confirm": False})
        check("restore without confirm → 400", response.status_code == 400, str(response.status_code))
        response = client.post(f"/api/snapshots/{sid}/restore", headers=admin, json={"confirm": True})
        check(
            "confirmed restore succeeds", response.status_code == 200, f"{response.status_code} {response.text[:160]}"
        )
        check("deleted file is back", (PHOTOS / "a.txt").exists() and (PHOTOS / "a.txt").read_text() == "alpha")
        response = client.post("/api/snapshots/nope123/restore", headers=admin, json={"confirm": True})
        check("restore of unknown id → 404", response.status_code == 404, str(response.status_code))

        # ── schedule validation + persistence ────────────────────────────
        response = client.put(
            "/api/snapshots/schedule",
            headers=admin,
            json={"enabled": True, "cron": "not a cron", "keep_count": 3, "keep_days": 0},
        )
        check("invalid cron → 400", response.status_code == 400, str(response.status_code))
        response = client.put(
            "/api/snapshots/schedule",
            headers=admin,
            json={"enabled": True, "cron": "0 3 * * *", "keep_count": 3, "keep_days": 14},
        )
        check("valid schedule saved", response.status_code == 200, str(response.status_code))
        response = client.get("/api/snapshots/schedule", headers=admin)
        schedule = (response.json() or {}).get("schedule") or {}
        check("schedule persisted", schedule.get("enabled") is True and schedule.get("keep_days") == 14, str(schedule))

        # ── retention: keep_count per share ──────────────────────────────
        second = client.post("/api/snapshots", headers=admin, json={"key": KEY}).json().get("snapshot") or {}
        second_id = str(second.get("id") or "")
        _age(sid, 3600)  # the first snapshot is an hour older → it must be the one pruned
        share_snapshots.set_schedule(True, "0 3 * * *", keep_count=1, keep_days=0, actor="test")
        removed = share_snapshots.apply_retention()
        remaining = [s.get("id") for s in share_snapshots.list_snapshots()]
        check(
            "keep_count=1 prunes the older snapshot",
            len(removed) == 1 and removed[0].get("id") == sid and second_id in remaining,
            f"removed={[s.get('id') for s in removed]} remaining={remaining}",
        )
        check(
            "pruned tree is gone from disk",
            not os.path.isdir(str(removed[0].get("snapshot_path", ""))) if removed else False,
        )

        # ── retention: keep_days ─────────────────────────────────────────
        share_snapshots.set_schedule(True, "0 3 * * *", keep_count=0, keep_days=1, actor="test")
        _age(second_id, 5 * 24 * 3600)
        removed = share_snapshots.apply_retention()
        check(
            "keep_days prunes the stale snapshot",
            any(s.get("id") == second_id for s in removed),
            str([s.get("id") for s in removed]),
        )

        # ── btrfs backend: attempted first, hardlink fallback on refusal ─
        fake_mounts = DATA_DIR / "fake-mounts"
        fake_mounts.write_text(f"{SHARE_ROOT} {SHARE_ROOT} btrfs rw 0 0\n")
        original_mounts = share_snapshots.MOUNTS_PATH
        original_run = share_snapshots._run
        try:
            share_snapshots.MOUNTS_PATH = str(fake_mounts)
            check("btrfs detected on the fake mount", share_snapshots.mount_fstype(str(PHOTOS)) == "btrfs")

            def _refuse(cmd, timeout=60):  # btrfs says "not a subvolume"
                return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="not a subvolume")

            share_snapshots._run = _refuse
            entry = share_snapshots.create_snapshot(KEY, actor="test", note="fallback")
            check("btrfs refusal falls back to hardlink", entry.get("backend") == "hardlink", str(entry.get("backend")))

            def _fake_btrfs(cmd, timeout=60):
                # argv: ["btrfs", "subvolume", "snapshot", "-r", <src>, <dest>]
                if cmd[:3] == ["btrfs", "subvolume", "snapshot"]:
                    shutil.copytree(
                        cmd[4], cmd[5], dirs_exist_ok=True, ignore=shutil.ignore_patterns(share_snapshots.SNAP_DIR_NAME)
                    )
                    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
                return original_run(cmd, timeout=timeout)

            share_snapshots._run = _fake_btrfs
            entry = share_snapshots.create_snapshot(KEY, actor="test", note="btrfs")
            check(
                "btrfs subvolume snapshot used when available",
                entry.get("backend") == "btrfs",
                str(entry.get("backend")),
            )
            btrfs_id = entry.get("id", "")
            # Restore from the btrfs-style snapshot too.
            os.remove(PHOTOS / "a.txt")
            result = share_snapshots.restore_snapshot(btrfs_id, actor="test")
            check("restore works from a btrfs snapshot", result.get("restored", 0) >= 1 and (PHOTOS / "a.txt").exists())
        finally:
            share_snapshots.MOUNTS_PATH = original_mounts
            share_snapshots._run = original_run

        # ── scheduler tick fires once per matching minute ────────────────
        now = datetime.now()
        share_snapshots.set_schedule(True, f"{now.minute} {now.hour} * * *", keep_count=0, keep_days=0, actor="test")
        share_snapshots._last_fired_minute = ""
        before = len(share_snapshots.list_snapshots())
        asyncio.run(share_snapshots._tick())
        after_first = len(share_snapshots.list_snapshots())
        asyncio.run(share_snapshots._tick())
        after_second = len(share_snapshots.list_snapshots())
        check("scheduler tick snapshots every share", after_first == before + 1, f"{before} → {after_first}")
        check(
            "scheduler does not double-fire in one minute",
            after_second == after_first,
            f"{after_first} → {after_second}",
        )

        # ── delete removes tree + store entry ────────────────────────────
        fresh = client.post("/api/snapshots", headers=admin, json={"key": KEY}).json().get("snapshot") or {}
        fresh_id = str(fresh.get("id") or "")
        response = client.delete(f"/api/snapshots/{fresh_id}", headers=admin)
        check("admin deletes a snapshot", response.status_code == 200, str(response.status_code))
        check(
            "deleted snapshot gone from listing", all(s.get("id") != fresh_id for s in share_snapshots.list_snapshots())
        )
        response = client.delete("/api/snapshots/ghost404", headers=admin)
        check("delete of unknown id → 404", response.status_code == 404, str(response.status_code))

    finally:
        path_scope.SHARED_ROOTS = _original_shared_roots
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        shutil.rmtree(SHARE_ROOT, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
