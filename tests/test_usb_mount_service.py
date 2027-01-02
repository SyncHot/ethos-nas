#!/usr/bin/env python3
"""Unit tests for USB mount fstab/automount safety logic.

No root, no block devices: tests the managed fstab options, mount-point
hardening, stable mount-point memory and the hot-plug automount planner.
"""

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import usb_mount_service as um  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def load_automount_module():
    path = ROOT / "deploy" / "ethos-usb-automount"
    loader = importlib.machinery.SourceFileLoader("ethos_usb_automount_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError("could not load deploy/ethos-usb-automount")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def main():
    print("[1] fstab options include systemd automount + nofail")
    line = um._fstab_entry(
        {"device": "/dev/sdb1", "partuuid": "p-1", "uuid": "u-1", "fstype": "ext4"},
        "/mnt/Backup",
    )
    check("PARTUUID is used", line.startswith("PARTUUID=p-1 /mnt/Backup ext4 "), line)
    for opt in ("defaults", "nofail", "x-systemd.automount", "x-systemd.device-timeout=10s"):
        check(f"option {opt}", opt in line.split()[3], line)
    check("ext4 fsck pass", line.endswith(" 0 2"), line)

    print("\n[2] mount-point hardening (root:root 0555)")
    tmp = Path(tempfile.mkdtemp(prefix="ethos-usb-unit-"))
    mp = tmp / "Backup"
    with mock.patch.object(um.os, "geteuid", return_value=0), mock.patch.object(um.os, "chown"):
        um._ensure_mount_point(str(mp), device="/dev/sdb1")
    check("mount point created", mp.is_dir(), str(mp))
    check("mode is 0555", (mp.stat().st_mode & 0o777) == 0o555, oct(mp.stat().st_mode & 0o777))

    print("\n[3] stable mount-point memory")
    state = tmp / "usb_mounts.json"
    with mock.patch.object(um, "STATE_PATH", str(state)), mock.patch.object(um, "MOUNT_ROOT", str(tmp / "mnt")):
        (tmp / "mnt").mkdir()
        (tmp / "mnt" / "Backup1").mkdir()
        um._remember("PARTUUID=abc", str(tmp / "mnt" / "Backup1"))
        memory = um._load_memory()
        check("memory round-trip", memory.get("PARTUUID=abc") == str(tmp / "mnt" / "Backup1"), str(memory))
        info = {"device": "/dev/sdc1", "name": "sdc1", "label": "Other", "partuuid": "abc", "uuid": ""}
        chosen = um._mount_point_for(info, preferred=memory.get("PARTUUID=abc"))
        check("reuses remembered path after sdb->sdc rename", chosen == str(tmp / "mnt" / "Backup1"), chosen)
        check("unit key prefers PARTUUID", um._unit_key({"partuuid": "abc", "uuid": "u"}) == "PARTUUID=abc")

    print("\n[4] hot-plug planner migrates fstab aliases + automount options")
    au = load_automount_module()
    root = Path(tempfile.mkdtemp(prefix="ethos-usb-plan-"))
    (root / "SharedDrive").mkdir()
    units = [
        {
            "device": "/dev/sdd1",
            "name": "sdd1",
            "label": "SharedDrive",
            "model": "Seagate",
            "fstype": "ext4",
            "partuuid": "shared-part",
            "uuid": "shared-uuid",
        }
    ]
    lines = [
        "# /etc/fstab",
        "UUID=root-uuid / ext4 defaults 0 1",
        "PARTUUID=shared-part /mnt/SharedDrive ext4 defaults 0 2",
        "PARTUUID=shared-part /media/marcin/SharedDrive ext4 defaults,nofail 0 2",
        "# >>> EthOS NAS USB mounts (managed by the Storage app)",
        "# <<< EthOS NAS USB mounts",
    ]
    new_lines, assignments = au.plan_fstab(lines, units, str(root))
    active = [ln for ln in new_lines if ln.strip() and not ln.startswith("#")]
    check("root entry untouched", any("UUID=root-uuid / ext4 defaults 0 1" in ln for ln in active))
    shared = [ln for ln in active if "PARTUUID=shared-part" in ln]
    check("both SharedDrive aliases preserved", len(shared) == 2, str(shared))
    check("both aliases in managed block with automount", all("x-systemd.automount" in ln and "nofail" in ln for ln in shared), str(shared))
    check("both assignments reported", {a["mountpoint"] for a in assignments} == {"/mnt/SharedDrive", "/media/marcin/SharedDrive"}, str(assignments))
    check("no duplicated managed block", new_lines.count(au.MANAGED_BEGIN) == 1 and new_lines.count(au.MANAGED_END) == 1)

    print("\n[5] newly plugged disk gets a stable /mnt path")
    root2 = Path(tempfile.mkdtemp(prefix="ethos-usb-plan2-"))
    new_unit = {
        "device": "/dev/sdb1",
        "name": "sdb1",
        "label": "Archive",
        "model": "Toshiba",
        "fstype": "ext4",
        "partuuid": "new-part",
        "uuid": "new-uuid",
    }
    new_lines2, assignments2 = au.plan_fstab(["UUID=root / ext4 defaults 0 1"], [new_unit], str(root2))
    check("new disk gets Archive under mount root", assignments2[0]["mountpoint"] == str(root2 / "Archive"), str(assignments2))
    check("new entry has automount", "x-systemd.automount" in "\n".join(new_lines2))
    # Second sync is idempotent.
    again, _ = au.plan_fstab(new_lines2, [new_unit], str(root2))
    check("planner is idempotent", again == new_lines2)

    print("\n[6] fstab write keeps one-time recovery backup")
    fstab = root2 / "fstab"
    fstab.write_text("UUID=root / ext4 defaults 0 1\n", encoding="utf-8")
    with mock.patch.object(au, "FSTAB_PATH", str(fstab)):
        au._write_fstab(new_lines2)
    backup = Path(str(fstab) + ".ethos-backup")
    check("backup created", backup.is_file() and "UUID=root" in backup.read_text())
    check("fstab replaced", "x-systemd.automount" in fstab.read_text())

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
