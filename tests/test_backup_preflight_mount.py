#!/usr/bin/env python3
"""Backup preflight must never makedirs on a root-fs mount-point placeholder."""

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import backup_layout, storage_guard as sg  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def main():
    mountpoint = f"/mnt/ethos-guard-test-{os.getpid()}"
    destination = os.path.join(mountpoint, "Drive")
    tmp = Path(tempfile.mkdtemp(prefix="ethos-backup-guard-"))
    fstab = tmp / "fstab"
    fstab.write_text(f"PARTUUID=abc {mountpoint} ext4 defaults,nofail,x-systemd.automount 0 2\n")
    mountinfo = tmp / "mountinfo"
    mountinfo.write_text(
        "1 0 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n"
        f"2 1 0:42 / {mountpoint} rw - autofs systemd-1 rw\n"
    )
    schedule = {
        "id": "sched-1",
        "type": "folder",
        "name": "Test",
        "source": "/tmp/test-source",
        "destination": destination,
        "skip_if_missing": True,
        "options": {},
    }
    with (
        mock.patch.object(sg, "FSTAB_PATH", str(fstab)),
        mock.patch.object(sg, "MOUNTINFO_PATH", str(mountinfo)),
        mock.patch.object(sg, "_state_path", return_value=str(tmp / "usb_mounts.json")),
    ):
        print("[1] unmounted USB target with idle autofs")
        result = backup_layout.preflight(schedule)
        check("preflight skips", result.get("skip") is True, str(result))
        check("ok remains false", result.get("ok") is False, str(result))
        check("code is volume_unmounted", result.get("code") == "volume_unmounted", str(result))
        err_text = str(result.get("error") or "")
        check("error readable and says not available", "not available" in err_text and "not mounted" in err_text, err_text)
        check("placeholder directory was not created", not os.path.exists(mountpoint), mountpoint)
        check("target folder was not created", not os.path.exists(destination), destination)

    print("\n[2] unmounted USB target with skip_if_missing=False")
    schedule_strict = dict(schedule, skip_if_missing=False)
    with (
        mock.patch.object(sg, "FSTAB_PATH", str(fstab)),
        mock.patch.object(sg, "MOUNTINFO_PATH", str(mountinfo)),
        mock.patch.object(sg, "_state_path", return_value=str(tmp / "usb_mounts.json")),
    ):
        result = backup_layout.preflight(schedule_strict)
        check("skip is false", result.get("skip") is False, str(result))
        check("error still names unavailable destination", "not available" in str(result.get("error") or ""), str(result.get("error") or ""))
        check("strict preflight did not create any directory", not os.path.exists(mountpoint), mountpoint)

    print("\n[3] mounted correct disk passes the guard and reaches normal checks")
    mountinfo_mounted = tmp / "mountinfo-mounted"
    mountinfo_mounted.write_text(
        "1 0 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n"
        f"2 1 8:17 / {mountpoint} rw - ext4 /dev/sdb1 rw\n"
    )
    target_dir = tmp / "source"
    target_dir.mkdir()
    with (
        mock.patch.object(sg, "FSTAB_PATH", str(fstab)),
        mock.patch.object(sg, "MOUNTINFO_PATH", str(mountinfo_mounted)),
        mock.patch.object(sg, "_state_path", return_value=str(tmp / "usb_mounts.json")),
        mock.patch.object(sg, "_device_aliases", return_value={"/dev/sdb1"}),
    ):
        # Destination still does not exist under the mounted volume; preflight
        # must pass the guard and give the ordinary "not available" skip.
        result = backup_layout.preflight(schedule)
        check("guard did not classify it as volume_unmounted", result.get("code") == "", str(result))
        check("normal missing-folder path is used", result.get("skip") is True and "not available" in result.get("error", ""), str(result))

    print("\n[4] volume skip notification is deduplicated per schedule/state")
    from backend.services import backup_engine

    backup_engine._VOLUME_ALERTED.clear()
    with mock.patch.object(backup_engine, "emit_event") as emit:
        backup_engine._notify_volume_skip({"id": "s-1", "name": "Nightly"}, "volume_unmounted", "Volume /mnt/Backup1 is not mounted")
        backup_engine._notify_volume_skip({"id": "s-1", "name": "Nightly"}, "volume_unmounted", "Volume /mnt/Backup1 is not mounted")
        check("one alert per schedule/state", emit.call_count == 1, str(emit.call_count))
        check("alert has dedupe_key", emit.call_args is not None and "dedupe_key" in emit.call_args.kwargs, str(emit.call_args))
    backup_engine._VOLUME_ALERTED.clear()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
