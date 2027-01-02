#!/usr/bin/env python3
"""Behavioral tests for the USB mount storage guard."""

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import storage_guard as sg  # noqa: E402
from backend.services import path_scope  # noqa: E402
from backend.services.storage_guard import ManagedVolume, MountInfo, StorageUnavailableError  # noqa: E402
from fastapi import HTTPException  # noqa: E402  # pyright: ignore[reportMissingImports]

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def main():
    root_mount = MountInfo("/", "ext4", "/dev/nvme0n1p2", "259:2")
    volume = ManagedVolume("/mnt/SharedDrive", "PARTUUID", "shared-part", "ext4")
    aliases = {"shared-part": {"/dev/sdb1"}}
    with mock.patch.object(sg, "_device_aliases", side_effect=lambda v: aliases.get(v.source_value, set())):
        print("[1] unmounted paths are blocked")
        err = sg.check_path("/mnt/SharedDrive/Drive/file.txt", volumes=[volume], mountinfo=[root_mount])
        check("root-filesystem fallback is volume_unmounted", isinstance(err, StorageUnavailableError) and err.code == sg.VOLUME_UNMOUNTED, repr(err))
        autofs = MountInfo("/mnt/SharedDrive", "autofs", "systemd-1", "0:42")
        err = sg.check_path("/mnt/SharedDrive/Drive/file.txt", volumes=[volume], mountinfo=[root_mount, autofs])
        check("idle autofs placeholder is volume_unmounted", isinstance(err, StorageUnavailableError) and err.code == sg.VOLUME_UNMOUNTED, repr(err))

        print("\n[2] mounted expected disk is allowed")
        mounted = MountInfo("/mnt/SharedDrive", "ext4", "/dev/sdb1", "8:17")
        check("matching source passes", sg.check_path("/mnt/SharedDrive/Drive/file.txt", volumes=[volume], mountinfo=[root_mount, mounted]) is None)
        check("unrelated /home path passes", sg.check_path("/home/marcin/file.txt", volumes=[volume], mountinfo=[root_mount]) is None)
        check("exact mount point passes", sg.check_path("/mnt/SharedDrive", volumes=[volume], mountinfo=[root_mount, mounted]) is None)

        print("\n[3] wrong disk mounted at the managed path is blocked")
        wrong = MountInfo("/mnt/SharedDrive", "ext4", "/dev/sdc1", "8:33")
        err = sg.check_path("/mnt/SharedDrive/Drive", volumes=[volume], mountinfo=[root_mount, wrong])
        check("foreign UUID/source is volume_mismatch", isinstance(err, StorageUnavailableError) and err.code == sg.VOLUME_MISMATCH, repr(err))

        print("\n[4] symlink escaping a mounted volume is blocked")
        tmp = Path(tempfile.mkdtemp(prefix="ethos-guard-symlink-"))
        mountpoint = tmp / "SharedDrive"
        mountpoint.mkdir()
        (mountpoint / "inside").mkdir()
        os.symlink("/etc/passwd", mountpoint / "escape")
        alias_volume = ManagedVolume(str(mountpoint), "PARTUUID", "shared-part", "ext4")
        fake_mount = MountInfo(str(mountpoint), "ext4", "/dev/sdb1", "8:17")
        err = sg.check_path(str(mountpoint / "escape"), volumes=[alias_volume], mountinfo=[root_mount, fake_mount])
        check("symlink out is volume_mismatch", isinstance(err, StorageUnavailableError) and err.code == sg.VOLUME_MISMATCH, repr(err))
        check("normal file inside passes", sg.check_path(str(mountpoint / "inside" / "x"), volumes=[alias_volume], mountinfo=[root_mount, fake_mount]) is None)

    print("\n[5] fstab aliases and usb_mounts memory are both collected")
    lines = [
        "UUID=root / ext4 defaults 0 1",
        "PARTUUID=shared-part /mnt/SharedDrive ext4 defaults 0 2",
        "PARTUUID=shared-part /media/marcin/SharedDrive ext4 defaults 0 2",
        "server:/export /mnt/nfs nfs defaults 0 0",
    ]
    parsed = sg.parse_fstab_volumes(lines)
    check("two SharedDrive aliases parsed", {v.mountpoint for v in parsed} == {"/mnt/SharedDrive", "/media/marcin/SharedDrive"}, str(parsed))
    check("non-USB nfs entry ignored", all(v.mountpoint != "/mnt/nfs" for v in parsed), str(parsed))
    memory = sg.parse_memory_volumes({"PARTUUID=other": "/mnt/Backup1"})
    check("memory mountpoint collected", len(memory) == 1 and memory[0].mountpoint == "/mnt/Backup1", str(memory))
    fstab = Path(tempfile.mkdtemp(prefix="ethos-guard-fstab-")) / "fstab"
    fstab.write_text("\n".join(lines) + "\n")
    state = fstab.parent / "usb_mounts.json"
    state.write_text('{"PARTUUID=backup": "/mnt/Backup2"}')
    combined = sg.load_managed_volumes(str(fstab), str(state))
    check("fstab + memory combined", {v.mountpoint for v in combined} == {"/mnt/SharedDrive", "/media/marcin/SharedDrive", "/mnt/Backup2"}, str(combined))
    state.write_text('{"version": 2, "volumes": {"PARTUUID=backup": {"path": "/mnt/Backup2", "label": "Backup2", "fstype": "ext4", "last_seen": "", "status": "ejected"}}}')
    combined_v2 = sg.load_managed_volumes(str(fstab), str(state))
    check("v2 registry memory parsed", any(v.mountpoint == "/mnt/Backup2" for v in combined_v2), str(combined_v2))

    print("\n[6] path_scope surfaces structured 409 for unmounted volume")
    tmp2 = Path(tempfile.mkdtemp(prefix="ethos-guard-scope-"))
    fstab2 = tmp2 / "fstab"
    fstab2.write_text("PARTUUID=abc /mnt/SharedDrive ext4 defaults,nofail,x-systemd.automount 0 2\n")
    mountinfo2 = tmp2 / "mountinfo"
    mountinfo2.write_text(
        "1 0 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n"
        "2 1 0:42 / /mnt/SharedDrive rw - autofs systemd-1 rw\n"
    )
    with (
        mock.patch.object(sg, "FSTAB_PATH", str(fstab2)),
        mock.patch.object(sg, "MOUNTINFO_PATH", str(mountinfo2)),
        mock.patch.object(sg, "_state_path", return_value=str(tmp2 / "usb_mounts.json")),
        path_scope.identity_scope(role="admin"),
    ):
        try:
            path_scope.sanitize("/mnt/SharedDrive/Drive/x")
            raised = None
        except HTTPException as exc:
            raised = exc
        check("sanitize raises 409", raised is not None and raised.status_code == 409, repr(raised))
        headers = getattr(raised, "headers", None) or {}
        check("error code header volume_unmounted", headers.get("X-Ethos-Error-Code") == "volume_unmounted", repr(headers))
        check("detail is readable", raised is not None and "not mounted" in str(raised.detail), str(raised.detail if raised else None))
        try:
            path_scope.sanitize_read("/mnt/SharedDrive/Drive/x")
            raised_read = None
        except HTTPException as exc:
            raised_read = exc
        check("sanitize_read also guarded", raised_read is not None and raised_read.status_code == 409, repr(raised_read))

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
