#!/usr/bin/env python3
"""Snapshot service + API (#144) — btrfs/zfs browse, file-level restore, rollback.

Unit level: the command runner and /proc/mounts are faked, so no root and no
real btrfs/zfs are needed (portable to the QA VM). API level: boots its own
instance with a temporary DATA_DIR (like test_audit_api.py) and checks auth,
the non-btrfs/zfs refusal and the audit trail.

Run: .venv/bin/python tests/test_snapshot_service.py
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "snapshot-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-snap-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import audit_service, snapshot_service as ss  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "snap-admin")
USER = _auth("user", "snap-user")


def _cp(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _write_mounts(lines):
    path = os.path.join(_tmp, "mounts")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in lines))
    ss.MOUNTS_PATH = path


# ── Unit: volume detection ───────────────────────────────────────────────────


def test_list_volumes():
    _write_mounts(
        [
            "/dev/sda2 / ext4 rw,relatime 0 0",
            "/dev/sdb1 /mnt/data btrfs rw,relatime 0 0",
            "pool/tank /srv/zfs zfs rw,relatime 0 0",
            "tmpfs /run tmpfs rw 0 0",
            "/dev/sdb1[/subvol] /mnt/data2 btrfs rw 0 0",
        ]
    )
    vols = ss.list_volumes()
    mps = [v["mountpoint"] for v in vols]
    check("list_volumes keeps btrfs+zfs only", mps == ["/mnt/data", "/mnt/data2", "/srv/zfs"], str(mps))
    check("list_volumes carries fstype", {v["mountpoint"]: v["fstype"] for v in vols}["/srv/zfs"] == "zfs")


def test_refuses_non_snapshot_volume():
    _write_mounts(["/dev/sda2 /mnt/ext4 ext4 rw 0 0"])
    try:
        ss.list_snapshots("/mnt/ext4")
        check("list refuses non-btrfs/zfs volume", False, "no error raised")
    except ss.SnapshotError as exc:
        check("list refuses non-btrfs/zfs volume", exc.status == 400, f"status={exc.status}")
    try:
        ss.rollback("/mnt/ext4", "x", True)
        check("rollback refuses non-btrfs/zfs volume", False, "no error raised")
    except ss.SnapshotError as exc:
        check("rollback refuses non-btrfs/zfs volume", exc.status == 400, f"status={exc.status}")
    try:
        ss.rollback("/nowhere-at-all", "x", True)
        check("rollback refuses unknown mountpoint", False, "no error raised")
    except ss.SnapshotError as exc:
        check("rollback refuses unknown mountpoint", exc.status == 400, f"status={exc.status}")


# ── Unit: btrfs listing ──────────────────────────────────────────────────────


def test_btrfs_listing():
    mount = os.path.join(_tmp, "btrfs-mnt")
    os.makedirs(os.path.join(mount, "@/.snapshots/1/snapshot"), exist_ok=True)
    os.makedirs(os.path.join(mount, "@/.snapshots/2/snapshot"), exist_ok=True)
    _write_mounts([f"/dev/sdb1 {mount} btrfs rw 0 0"])
    real_run = ss._run

    def fake_run(cmd, timeout=20):
        if cmd[:3] == ["btrfs", "subvolume", "list"]:
            return _cp(
                stdout=(
                    "ID 256 gen 9 top level 5 path @\n"
                    "ID 257 gen 9 top level 5 path @/.snapshots/1/snapshot\n"
                    "ID 258 gen 9 top level 5 path @/.snapshots/2/snapshot\n"
                )
            )
        return real_run(cmd, timeout=timeout)

    ss._run = fake_run
    try:
        snaps = ss.list_snapshots(mount)
        names = [s["name"] for s in snaps]
        check(
            "btrfs listing parses subvolumes",
            names == ["@", "@/.snapshots/1/snapshot", "@/.snapshots/2/snapshot"],
            str(names),
        )
        types_by_name = {s["name"]: s["type"] for s in snaps}
        check(
            "btrfs listing tags snapshot vs subvolume",
            types_by_name["@"] == "subvolume" and types_by_name["@/.snapshots/1/snapshot"] == "snapshot",
            str(types_by_name),
        )
        check("btrfs listing carries create time", all(s["created"] > 0 for s in snaps))
    finally:
        ss._run = real_run


# ── Unit: zfs listing ────────────────────────────────────────────────────────


def test_zfs_listing():
    mount = "/srv/zfs"
    _write_mounts([f"pool/tank {mount} zfs rw 0 0"])
    real_run = ss._run

    def fake_run(cmd, timeout=20):
        if cmd[:2] == ["zfs", "list"] and "name,mountpoint" in cmd:
            return _cp(stdout="pool\t/mnt/pool\npool/tank\t/srv/zfs\n")
        if cmd[:2] == ["zfs", "list"] and "snapshot" in cmd:
            return _cp(
                stdout=(
                    "pool/tank@daily\t1700000000\t1048576\t2097152\n"
                    "pool/tank/child@weekly\t1700086400\t2048\t4096\n"
                    "other/pool@nope\t1700000000\t1\t1\n"
                )
            )
        return real_run(cmd, timeout=timeout)

    ss._run = fake_run
    try:
        snaps = ss.list_snapshots(mount)
        names = [s["name"] for s in snaps]
        check("zfs listing short names + dataset filter", names == ["daily", "weekly"], str(names))
        by_name = {s["name"]: s for s in snaps}
        check("zfs creation epoch kept", by_name["daily"]["created"] == 1700000000)
        check(
            "zfs browse path under .zfs/snapshot",
            by_name["daily"]["path"] == os.path.join(mount, ".zfs", "snapshot", "daily"),
            by_name["daily"]["path"],
        )
    finally:
        ss._run = real_run


# ── Unit: browse + escape guard ──────────────────────────────────────────────


def test_browse_and_escape():
    mount = os.path.join(_tmp, "btrfs-mnt2")
    snap_dir = os.path.join(mount, "@/.snapshots/1/snapshot")
    os.makedirs(os.path.join(snap_dir, "docs"), exist_ok=True)
    with open(os.path.join(snap_dir, "docs", "a.txt"), "w", encoding="utf-8") as fh:
        fh.write("hello")
    _write_mounts([f"/dev/sdb1 {mount} btrfs rw 0 0"])
    real_run = ss._run

    def fake_run(cmd, timeout=20):
        if cmd[:3] == ["btrfs", "subvolume", "list"]:
            return _cp(stdout=f"ID 256 gen 9 top level 5 path @/.snapshots/1/snapshot\n")
        return real_run(cmd, timeout=timeout)

    ss._run = fake_run
    try:
        data = ss.browse_snapshot(mount, "@/.snapshots/1/snapshot", "")
        check("browse lists snapshot root", [e["name"] for e in data["entries"]] == ["docs"], str(data["entries"]))
        data2 = ss.browse_snapshot(mount, "@/.snapshots/1/snapshot", "docs")
        check("browse lists nested dir", [e["name"] for e in data2["entries"]] == ["a.txt"])
        try:
            ss.browse_snapshot(mount, "@/.snapshots/1/snapshot", "../../etc")
            check("browse refuses path escape", False, "no error raised")
        except ss.SnapshotError as exc:
            check("browse refuses path escape", exc.status == 403, f"status={exc.status}")
    finally:
        ss._run = real_run


# ── Unit: restore op with progress ───────────────────────────────────────────


def test_restore_op():
    mount = os.path.join(_tmp, "btrfs-mnt3")
    snap_dir = os.path.join(mount, "@/.snapshots/1/snapshot")
    os.makedirs(os.path.join(snap_dir, "sub"), exist_ok=True)
    with open(os.path.join(snap_dir, "file.txt"), "w", encoding="utf-8") as fh:
        fh.write("payload" * 1000)
    with open(os.path.join(snap_dir, "sub", "inner.txt"), "w", encoding="utf-8") as fh:
        fh.write("inner")
    dest = os.path.join(_tmp, "restore-dest")
    os.makedirs(dest, exist_ok=True)
    _write_mounts([f"/dev/sdb1 {mount} btrfs rw 0 0"])
    real_run = ss._run

    def fake_run(cmd, timeout=20):
        if cmd[:3] == ["btrfs", "subvolume", "list"]:
            return _cp(stdout="ID 256 gen 9 top level 5 path @/.snapshots/1/snapshot\n")
        return real_run(cmd, timeout=timeout)

    ss._run = fake_run
    try:

        async def run():
            op_id = await ss.start_restore(mount, "@/.snapshots/1/snapshot", ["file.txt", "sub"], dest)
            for _ in range(200):
                op = ss.get_restore_op(op_id)
                if op and op["status"] != "running":
                    return op
                await asyncio.sleep(0.02)
            return None

        op = asyncio.run(run())
        check("restore op completes", op is not None and op["status"] == "done", str(op and op.get("details")))
        check("restore copied file", os.path.isfile(os.path.join(dest, "file.txt")))
        check("restore copied dir tree", os.path.isfile(os.path.join(dest, "sub", "inner.txt")))
        check(
            "restore byte progress reported",
            op is not None and op["bytes_total"] > 0 and op["bytes_done"] == op["bytes_total"],
            str(op and (op["bytes_done"], op["bytes_total"])),
        )
        check("restore counts success", op is not None and op["succeeded"] == 2 and op["failed"] == 0)

        # escape + unknown snapshot guards
        try:
            asyncio.run(ss.start_restore(mount, "@/.snapshots/1/snapshot", ["../../etc"], dest))
            check("restore refuses path escape", False, "no error raised")
        except ss.SnapshotError as exc:
            check("restore refuses path escape", exc.status == 403, f"status={exc.status}")
        try:
            asyncio.run(ss.start_restore(mount, "nope", ["file.txt"], dest))
            check("restore refuses unknown snapshot", False, "no error raised")
        except ss.SnapshotError as exc:
            check("restore refuses unknown snapshot", exc.status == 404, f"status={exc.status}")
    finally:
        ss._run = real_run


# ── Unit: rollback (confirm, audit, zfs command, btrfs busy refusal) ─────────


def test_rollback():
    mount = "/srv/zfs"
    _write_mounts([f"pool/tank {mount} zfs rw 0 0"])
    real_run = ss._run
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=20):
        calls.append(cmd)
        if cmd[:2] == ["zfs", "list"] and "name,mountpoint" in cmd:
            return _cp(stdout=f"pool/tank\t{mount}\n")
        if cmd[:2] == ["zfs", "list"] and "snapshot" in cmd:
            return _cp(stdout="pool/tank@daily\t1700000000\t1024\t2048\n")
        if cmd[:2] == ["zfs", "rollback"]:
            return _cp()
        return real_run(cmd, timeout=timeout)

    ss._run = fake_run
    try:
        # confirm required (AC #3)
        try:
            ss.rollback(mount, "daily", False, actor="snap-admin")
            check("rollback requires confirmation", False, "no error raised")
        except ss.SnapshotError as exc:
            check("rollback requires confirmation", exc.status == 400, f"status={exc.status}")

        result = ss.rollback(mount, "daily", True, actor="snap-admin")
        check("zfs rollback ok", result.get("ok") is True, str(result))
        check(
            "zfs rollback uses recursive command",
            any(c[:3] == ["zfs", "rollback", "-r"] and c[3] == "pool/tank@daily" for c in calls),
            str(calls),
        )
        events = audit_service.list_events(limit=50).get("events", [])
        check(
            "rollback audited",
            any(e.get("action") == "snapshot.rollback" and e.get("user") == "snap-admin" for e in events),
            str([e.get("action") for e in events][-5:]),
        )

        # btrfs busy refusal keeps the safety snapshot
        bmount = os.path.join(_tmp, "btrfs-rb")
        os.makedirs(os.path.join(bmount, "@/.snapshots/1/snapshot"), exist_ok=True)
        _write_mounts([f"/dev/sdb1 {bmount} btrfs rw 0 0"])
        bcalls: list[list[str]] = []

        def fake_btrfs(cmd, timeout=20):
            bcalls.append(cmd)
            if cmd[:3] == ["btrfs", "subvolume", "list"]:
                return _cp(
                    stdout=("ID 255 gen 9 top level 5 path @\nID 256 gen 9 top level 5 path @/.snapshots/1/snapshot\n")
                )
            if cmd[:3] == ["btrfs", "subvolume", "delete"]:
                return _cp(returncode=1, stderr="ERROR: subvolume is busy")
            return _cp()

        ss._run = fake_btrfs
        try:
            ss.rollback(bmount, "@/.snapshots/1/snapshot", True, actor="snap-admin")
            check("btrfs busy rollback refused", False, "no error raised")
        except ss.SnapshotError as exc:
            check("btrfs busy rollback refused", exc.status == 409, f"status={exc.status}")
        check(
            "btrfs safety snapshot taken before delete",
            any(c[:3] == ["btrfs", "subvolume", "snapshot"] for c in bcalls)
            and any(c[:3] == ["btrfs", "subvolume", "delete"] for c in bcalls),
            str(bcalls),
        )
    finally:
        ss._run = real_run


# ── API level ────────────────────────────────────────────────────────────────


def test_api():
    r = client.get("/api/storage/snapshots")
    check("snapshots requires auth", r.status_code == 401, f"got {r.status_code}")
    r = client.get("/api/storage/snapshots", headers=USER)
    check("snapshots admin-only (403 for user)", r.status_code == 403, f"got {r.status_code}")
    r = client.get("/api/storage/snapshots", headers=ADMIN)
    check("admin lists volumes", r.status_code == 200 and "volumes" in r.json(), f"got {r.status_code}")
    r = client.post(
        "/api/storage/snapshots/rollback",
        headers=ADMIN,
        json={"mountpoint": "/definitely-not-mounted-xyz", "snapshot": "x", "confirm": True},
    )
    check("rollback refuses unknown mount (400)", r.status_code == 400, f"got {r.status_code}: {r.text[:120]}")
    r = client.get("/api/storage/snapshots/items?mountpoint=/definitely-not-mounted-xyz", headers=ADMIN)
    check("items refuses unknown mount (400)", r.status_code == 400, f"got {r.status_code}")
    r = client.get("/api/storage/snapshots/ops/deadbeef", headers=ADMIN)
    check("unknown op 404", r.status_code == 404, f"got {r.status_code}")


def main():
    try:
        test_list_volumes()
        test_refuses_non_snapshot_volume()
        test_btrfs_listing()
        test_zfs_listing()
        test_browse_and_escape()
        test_restore_op()
        test_rollback()
        test_api()
    finally:
        ss.MOUNTS_PATH = "/proc/mounts"
        shutil.rmtree(_tmp, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
