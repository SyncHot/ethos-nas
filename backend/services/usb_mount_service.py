"""EthOS NAS — USB Mount Service

Persistent mount/unmount of USB storage partitions from the Storage app.

Design:
- "Mount"  = create a stable mount point under /mnt, add an fstab entry with
  `defaults,nofail`, and mount it now via `mount <mp>` (resolved through
  fstab, so runtime behaviour is identical to boot-time behaviour).
- "Unmount" = unmount the partition and remove every fstab line that
  references it, so it will not come back on reboot.

Mount-point stability (no folder churn under /mnt):
- The last mount point used for each partition is remembered in a JSON file
  (<DATA_DIR>/usb_mounts.json) keyed by PARTUUID (or fs UUID), so re-mounting
  — even after the kernel renames the device sdb→sdc on re-plug — reuses the
  same path instead of creating /mnt/xxx_2, _3, …
- The Mount action accepts an explicit folder name (e.g. "Backups") which
  becomes the stable path from then on.
- Unmount waits for lazy-unmounted entries to drain and removes the now-empty
  directory; dying `shutdown` mounts in /proc/mounts never block reuse.
- Boot safety: entries always carry `nofail`, so systemd only *wants* (never
  *requires*) the mount unit — if the drive is disconnected at boot time the
  system still boots normally.

fstab layout: our entries live in a clearly marked block appended to
/etc/fstab:

    # >>> EthOS NAS USB mounts (managed by the Storage app)
    PARTUUID=... /mnt/Label ext4 defaults,nofail 0 2
    # <<< EthOS NAS USB mounts

The block is rewritten atomically on every change. Unmount additionally
removes pre-existing (manually added) lines that reference the same
partition, so "unmount" is always permanent.

Privileges: works when the server runs as root; for unprivileged dev mode it
falls back to `sudo -n` — see setup_scripts/setup_service.sh.
"""

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
import threading
import time
from pathlib import Path
from typing import Optional

from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.usb_mount_service")

FSTAB_PATH = "/etc/fstab"
MOUNT_ROOT = "/mnt"
# Managed fstab options: automount protects the mount point with an autofs
# placeholder when the disk is absent (even root/Samba/containers cannot fall
# through to the directory on the root filesystem). `nofail` keeps boot safe.
FSTAB_OPTIONS = "defaults,nofail,x-systemd.automount,x-systemd.device-timeout=10s"
MOUNT_POINT_MODE = 0o555
# Privileged helper installed by setup_scripts/setup_service.sh — re-validates
# USB transport before exec'ing the requested command as root. One wildcard-free
# sudoers rule covers every device-scoped operation (classic sudo and sudo-rs).
WRAPPER = "/usr/local/bin/ethos-usb-partition"
STATE_PATH: Optional[str] = None  # override for tests (default <DATA_DIR>/usb_mounts.json)
MANAGED_BEGIN = "# >>> EthOS NAS USB mounts (managed by the Storage app)"
MANAGED_END = "# <<< EthOS NAS USB mounts"

# Filesystems the UI offers to mount. Everything else (LVM2_member, swap,
# crypto_LUKS, ...) is shown but not actionable.
MOUNTABLE_FSTYPES = {
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "vfat",
    "exfat",
    "ntfs",
    "ntfs3",
}

# fsck pass number in fstab (field 6)
_FSCK_PASS = {"ext2": 2, "ext3": 2, "ext4": 2}

_DEV_RE = re.compile(
    r"^/dev/(sd[a-z]+\d*|vd[a-z]+\d*|xvd[a-z]+\d*"
    r"|nvme\d+n\d+(p\d+)?|mmcblk\d+(p\d+)?)$"
)


class UsbMountError(Exception):
    """User-facing error (message is safe to show in the UI)."""


# ── Privileged execution ────────────────────────────────────────────────────


def _run_privileged(
    cmd: list[str], timeout: int = 30, input_text: Optional[str] = None, device: Optional[str] = None
) -> subprocess.CompletedProcess:
    """Run a command that needs root; as non-root go straight to `sudo -n`.

    A direct attempt is only made when already running as root — otherwise the
    binary would run and exit with EPERM ("must be superuser") without ever
    reaching the sudo fallback. Unprivileged:
      - with `device`: via the ethos-usb-partition helper, which re-validates
        USB transport before exec'ing as root (one wildcard-free rule);
      - otherwise: directly (`sudo -n <cmd>`), matching the specific rules in
        setup_scripts/setup_service.sh.

    Raises UsbMountError with a clear hint when sudo is missing or not allowed.
    """
    if os.geteuid() == 0:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)

    if device is not None and not os.path.exists(WRAPPER):
        raise UsbMountError(
            f"`{' '.join(cmd)}` needs root. Run setup_scripts/setup_service.sh "
            "as root to install the USB helper and NOPASSWD rules."
        )
    full_cmd = (["sudo", "-n", WRAPPER, device, "--"] + cmd) if device is not None else ["sudo", "-n"] + cmd

    try:
        result = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
        )
    except FileNotFoundError as exc:
        raise UsbMountError(
            "Permission denied and `sudo` is not available. Run setup_scripts/setup_service.sh as root."
        ) from exc
    if result.returncode != 0:
        err = (result.stderr or "").lower()
        if "password" in err or "not allowed" in err or "may not run sudo" in err:
            raise UsbMountError(
                f"`{cmd[0]}` requires passwordless sudo. Run setup_scripts/setup_service.sh "
                "as root for NOPASSWD access."
            )
    return result


def _run_checked(
    cmd: list[str], timeout: int = 30, input_text: Optional[str] = None, device: Optional[str] = None
) -> subprocess.CompletedProcess:
    """Run a privileged command and raise UsbMountError on non-zero exit."""
    result = _run_privileged(cmd, timeout=timeout, input_text=input_text, device=device)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise UsbMountError(f"{' '.join(cmd)} failed: {detail}" if detail else f"{' '.join(cmd)} failed")
    return result


# ── Device discovery ────────────────────────────────────────────────────────


def _lsblk_tree() -> list[dict]:
    """Full lsblk JSON tree (disks + partitions) with transport info."""
    try:
        result = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,TRAN,MODEL,FSTYPE,PARTUUID,UUID,LABEL,MOUNTPOINT"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            raise UsbMountError(f"lsblk failed: {result.stderr.strip()}")
        data = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise UsbMountError(f"Could not read block devices: {exc}") from exc
    return data.get("blockdevices", [])


def _find_node(nodes: list[dict], name: str) -> tuple[Optional[dict], Optional[dict]]:
    """Find a node by kernel name; returns (node, parent_disk_or_None)."""
    for node in nodes:
        if node.get("name") == name:
            return node, None
        found = _find_node(node.get("children", []) or [], name)
        if found and found[0] is not None:
            child, _ = found
            # parent disk is the top-level ancestor with type "disk"
            return child, node if node.get("type") == "disk" else None
    return None, None


def _resolve_device(device: str) -> dict:
    """Validate a device path and resolve it to a USB partition descriptor.

    Returns a dict with: device, name, label, size_bytes, fstype, partuuid,
    uuid, mountpoint (current or ""), is_usb.
    Raises UsbMountError for anything that is not a real USB storage unit.
    """
    dev = os.path.normpath(device) if device else ""
    if not _DEV_RE.match(dev):
        raise UsbMountError(f"Invalid device name: {device!r}")

    short = dev.rsplit("/", 1)[-1]
    tree = _lsblk_tree()
    node, parent = _find_node(tree, short)
    if node is None:
        raise UsbMountError(f"Device not found: {dev}")

    # The transport of the whole disk decides whether this is USB storage.
    tran = (parent or node).get("tran") or ""
    if tran != "usb":
        raise UsbMountError(f"{dev} is not a USB device (transport: {tran or 'unknown'})")

    fstype = (node.get("fstype") or "").strip()
    mountpoint = (node.get("mountpoint") or "").strip()
    return {
        "device": dev,
        "name": short,
        "label": (node.get("label") or "").strip(),
        "size_bytes": int(node.get("size", 0) or 0),
        "fstype": fstype,
        "partuuid": (node.get("partuuid") or "").strip(),
        "uuid": (node.get("uuid") or "").strip(),
        "mountpoint": mountpoint,
    }


def list_usb_devices() -> list[dict]:
    """USB disks with their mountable units (partitions, or the whole disk).

    Each unit carries everything the UI needs: device path, label, size,
    fstype, stable identifiers, current mount point and whether a managed
    fstab entry exists for it.
    """
    tree = _lsblk_tree()
    managed_lines = _managed_entries()
    memory = _load_memory()  # remembered mount points (stable paths)
    registry = _load_registry()["volumes"]
    devices = []
    for disk in tree:
        if (disk.get("tran") or "") != "usb" or disk.get("type") != "disk":
            continue

        children = [c for c in (disk.get("children") or []) if c.get("type") == "part"]
        # Whole-disk filesystems (no partition table) are mountable too.
        units = children if children else ([disk] if disk.get("fstype") else [])

        partitions = []
        for unit in units:
            name = unit.get("name", "")
            fstype = (unit.get("fstype") or "").strip()
            partuuid = (unit.get("partuuid") or "").strip()
            uuid = (unit.get("uuid") or "").strip()
            mountpoint = (unit.get("mountpoint") or "").strip()
            key = _unit_key(unit)
            entry = registry.get(key) or {}
            if not isinstance(entry, dict):
                entry = {}
            status = "unsupported" if fstype not in MOUNTABLE_FSTYPES else "ready"
            if bool(mountpoint):
                status = "mounted"
            elif entry.get("status") == "ejected":
                status = "ejected"
            partitions.append(
                {
                    "device": f"/dev/{name}",
                    "name": name,
                    "label": (unit.get("label") or "").strip(),
                    "size_bytes": int(unit.get("size", 0) or 0),
                    "fstype": fstype,
                    "mountable": fstype in MOUNTABLE_FSTYPES,
                    "partuuid": partuuid,
                    "uuid": uuid,
                    "key": key,
                    "mounted": bool(mountpoint),
                    "mountpoint": mountpoint,
                    "last_mountpoint": memory.get(key, ""),
                    "status": status,
                    "ejected": status == "ejected",
                    "last_seen": str(entry.get("last_seen") or ""),
                    "managed": any(
                        _line_matches_device(line, partuuid, uuid, f"/dev/{name}", mountpoint) for line in managed_lines
                    ),
                }
            )

        devices.append(
            {
                "device": f"/dev/{disk.get('name', '')}",
                "name": disk.get("name", ""),
                "model": (disk.get("model") or "").strip(),
                "label": (disk.get("label") or "").strip(),
                "size_bytes": int(disk.get("size", 0) or 0),
                "partitions": partitions,
            }
        )
    return devices


# ── fstab management ────────────────────────────────────────────────────────


def _read_fstab() -> list[str]:
    try:
        with open(FSTAB_PATH) as f:
            return f.read().splitlines()
    except PermissionError:
        result = subprocess.run(
            ["cat", FSTAB_PATH],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            raise UsbMountError(f"Cannot read {FSTAB_PATH}: {result.stderr.strip()}")
        return result.stdout.splitlines()


def _write_fstab(lines: list[str]) -> None:
    """Atomically replace /etc/fstab (direct write, or `sudo tee` fallback)."""
    content = "\n".join(lines) + "\n"
    try:
        # Keep a one-time recovery copy before mutating fstab.
        backup = FSTAB_PATH + ".ethos-backup"
        if not os.path.exists(backup):
            try:
                with open(FSTAB_PATH, "r") as src:
                    original = src.read()
                with open(backup, "w") as dst:
                    dst.write(original)
                os.chmod(backup, 0o600)
            except OSError:
                logger.warning("Could not create fstab backup at %s", backup, exc_info=True)
        tmp = FSTAB_PATH + ".ethos-tmp"
        with open(tmp, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, FSTAB_PATH)
        logger.info("fstab updated (direct write)")
    except PermissionError:
        result = _run_privileged(["tee", FSTAB_PATH], input_text=content)
        if result.returncode != 0:
            raise UsbMountError(
                f"Cannot write {FSTAB_PATH}: {(result.stderr or '').strip()}. "
                "Run setup_scripts/setup_service.sh as root to install the USB helper and NOPASSWD rules."
            )
        logger.info("fstab updated (via sudo tee)")


def _managed_entries(lines: Optional[list[str]] = None) -> list[str]:
    """Return the fstab entry lines inside our managed block."""
    if lines is None:
        lines = _read_fstab()
    entries: list[str] = []
    in_block = False
    for line in lines:
        stripped = line.strip()
        if stripped == MANAGED_BEGIN:
            in_block = True
            continue
        if stripped == MANAGED_END:
            in_block = False
            continue
        if in_block and stripped and not stripped.startswith("#"):
            entries.append(stripped)
    return entries


def _split_managed(lines: list[str]) -> tuple[list[str], list[str]]:
    """Split fstab lines into (lines_without_block, managed_entries)."""
    kept: list[str] = []
    entries: list[str] = []
    in_block = False
    for line in lines:
        stripped = line.strip()
        if stripped == MANAGED_BEGIN:
            in_block = True
            continue
        if stripped == MANAGED_END:
            in_block = False
            continue
        if in_block:
            if stripped and not stripped.startswith("#"):
                entries.append(stripped)
            continue
        kept.append(line)
    return kept, entries


def _render_fstab(kept: list[str], entries: list[str]) -> list[str]:
    """Rebuild fstab lines with the managed block appended at the end."""
    out = [line for line in kept]
    # Drop trailing blank lines so the block sits cleanly at EOF.
    while out and not out[-1].strip():
        out.pop()
    if entries:
        out.append(MANAGED_BEGIN)
        out.extend(entries)
        out.append(MANAGED_END)
    return out


def _line_matches_device(
    line: str,
    partuuid: str,
    uuid: str,
    devpath: str,
    mountpoint: str,
    unscoped_uuid: bool = False,
) -> bool:
    """True if an fstab line references this partition.

    PARTUUID matches are unique per partition and safe on their own. UUID/
    device-path matches are normally scoped to the known mount point so we
    never touch entries for other partitions that happen to share a
    filesystem UUID; with ``unscoped_uuid=True`` (mount flow, only used when
    the partition has a PARTUUID) they match at any mount point — this is
    what prevents duplicate boot-time mounts of the same partition.
    """
    fields = line.split()
    if len(fields) < 2:
        return False
    what, where = fields[0], fields[1]
    # UUIDs are case-insensitive; fstab lines may use any casing.
    what_l = what.lower()
    if partuuid and what_l == f"partuuid={partuuid.lower()}":
        return True
    if uuid and what_l == f"uuid={uuid.lower()}":
        if unscoped_uuid:
            return True
        if mountpoint and where == mountpoint:
            return True
    if mountpoint and where == mountpoint and what == devpath:
        return True
    return False


def _fstab_what(info: dict) -> str:
    """Stable identifier for the fstab `what` field."""
    if info["partuuid"]:
        return f"PARTUUID={info['partuuid']}"
    if info["uuid"]:
        return f"UUID={info['uuid']}"
    return info["device"]


def _current_mount_points(include_dying: bool = True) -> set[str]:
    """Mount points currently in /proc/mounts.

    Lazy-unmounted filesystems linger with the `shutdown` option until their
    last file handle closes; with include_dying=False those dying entries are
    excluded so they never block reusing a path.
    """
    out: set[str] = set()
    try:
        with open("/proc/mounts") as f:
            for row in f.read().splitlines():
                parts = row.split()
                if len(parts) < 2:
                    continue
                opts = parts[2].split(",") if len(parts) > 2 else []
                if not include_dying and "shutdown" in opts:
                    continue
                out.add(parts[1])
    except OSError:
        pass  # intentional: a failure here must not break the caller
    return out


# ── Mount-point memory (stable paths across mount/unmount cycles) ───────────

_MEMORY_LOCK = threading.Lock()


def _state_file() -> str:
    if STATE_PATH:
        return STATE_PATH
    from backend.config import settings

    return os.path.join(str(settings.DATA_DIR), "usb_mounts.json")


STATE_VERSION = 2


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_registry(data) -> dict:
    """Migrate the legacy bare map or normalize the v2 volume registry."""
    volumes: dict[str, dict] = {}
    if isinstance(data, dict) and isinstance(data.get("volumes"), dict):
        raw = data["volumes"]
    elif isinstance(data, dict):
        raw = data
    else:
        raw = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, str):
            volumes[key] = {
                "path": value,
                "label": "",
                "fstype": "",
                "last_seen": "",
                "status": "ready",
            }
        elif isinstance(value, dict):
            path = value.get("path")
            if not isinstance(path, str):
                continue
            volumes[key] = {
                "path": path,
                "label": str(value.get("label") or ""),
                "fstype": str(value.get("fstype") or ""),
                "last_seen": str(value.get("last_seen") or ""),
                "status": str(value.get("status") or "ready"),
            }
    return {"version": STATE_VERSION, "volumes": volumes}


def _read_raw_state() -> dict:
    try:
        with open(_state_file()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 — corrupt memory must not break mounts
        logger.warning("usb mount memory unreadable (%s) — starting fresh", exc)
        return {}


def _load_registry() -> dict:
    return _normalize_registry(_read_raw_state())


def _save_registry(registry: dict) -> None:
    normalized = _normalize_registry(registry)
    try:
        # json_store (#425): mkstemp + fsync + os.replace under a per-path lock.
        json_store.get(Path(_state_file()), dict).save(normalized)
    except Exception as exc:  # noqa: BLE001 — memory is best-effort
        logger.warning("could not persist usb mount memory: %s", exc)


def _load_memory() -> dict[str, str]:
    """Compatibility view {PARTUUID=…|UUID=…: mountpoint} from the registry."""
    reg = _load_registry()
    return {key: entry["path"] for key, entry in reg["volumes"].items() if entry.get("path")}


def _save_memory(mem: dict[str, str]) -> None:
    """Compatibility writer for the bare map (keeps registry metadata)."""
    reg = _load_registry()
    existing = reg["volumes"]
    volumes: dict[str, dict] = {}
    for key, path in mem.items():
        if not isinstance(key, str) or not isinstance(path, str):
            continue
        entry = dict(existing.get(key) or {})
        entry.update({"path": path})
        entry.setdefault("label", "")
        entry.setdefault("fstype", "")
        entry.setdefault("last_seen", "")
        entry.setdefault("status", "ready")
        volumes[key] = entry
    reg["volumes"] = volumes
    _save_registry(reg)


def _update_registry(key: str, **fields) -> None:
    if not key:
        return
    with _MEMORY_LOCK:
        reg = _load_registry()
        volumes = reg["volumes"]
        entry = dict(volumes.get(key) or {})
        entry.setdefault("path", "")
        entry.setdefault("label", "")
        entry.setdefault("fstype", "")
        entry.setdefault("last_seen", "")
        entry.setdefault("status", "ready")
        entry.update({k: v for k, v in fields.items() if v is not None})
        if not entry["last_seen"]:
            entry["last_seen"] = _now_iso()
        volumes[key] = entry
        if len(volumes) > 1000:
            volumes.clear()
            volumes[key] = entry
        _save_registry(reg)


def list_registry_volumes() -> list[dict]:
    """All remembered volumes (including disconnected/ejected ones)."""
    reg = _load_registry()["volumes"]
    return [{"key": key, **entry} for key, entry in sorted(reg.items())]


def _unit_key(unit: dict) -> str:
    """Stable identity for mount-point memory: PARTUUID, else fs UUID."""
    partuuid = (unit.get("partuuid") or "").strip()
    if partuuid:
        return f"PARTUUID={partuuid}"
    uuid_ = (unit.get("uuid") or "").strip()
    return f"UUID={uuid_}" if uuid_ else ""


def _remember(
    key: str,
    mountpoint: str,
    *,
    label: str = "",
    fstype: str = "",
    status: str = "mounted",
) -> None:
    if not key or not mountpoint:
        return
    with _MEMORY_LOCK:
        reg = _load_registry()
        volumes = reg["volumes"]
        if len(volumes) > 1000:  # pathological growth guard
            volumes.clear()
        entry = dict(volumes.get(key) or {})
        entry.update(
            {
                "path": mountpoint,
                "label": label or str(entry.get("label") or ""),
                "fstype": fstype or str(entry.get("fstype") or ""),
                "last_seen": _now_iso(),
                "status": status,
            }
        )
        volumes[key] = entry
        _save_registry(reg)


def forget_mountpoint(key: str) -> None:
    """Drop the remembered path for a partition (after format/delete/init)."""
    if not key:
        return
    with _MEMORY_LOCK:
        reg = _load_registry()
        if key in reg["volumes"]:
            del reg["volumes"][key]
            _save_registry(reg)


def _sanitize_folder(folder: str) -> str:
    """Turn user input into a safe single folder name (no paths, no junk)."""
    name = os.path.basename((folder or "").strip().strip("/"))
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    if not name:
        raise UsbMountError(f"Invalid mount folder name: {folder!r}")
    return name


def _mount_point_for(info: dict, preferred: Optional[str] = None, folder: Optional[str] = None) -> str:
    """Derive a stable, unique mount point under /mnt for this partition.

    Preference order: an explicit `preferred` full path (the remembered one),
    then a user-chosen `folder` name, then the volume label or device name.
    A candidate is usable when it is not currently mounted and either does
    not exist yet or exists as an empty directory (we never hide files by
    mounting over a non-empty directory).
    """
    taken = _current_mount_points(include_dying=False)

    def usable(mp: str) -> bool:
        if mp in taken:
            return False
        if os.path.exists(mp):
            try:
                return len(os.listdir(mp)) == 0
            except OSError:
                return False
        return True

    if preferred and usable(preferred):
        return preferred

    base = (
        _sanitize_folder(folder)
        if folder
        else re.sub(r"[^A-Za-z0-9._-]", "_", info["label"]).strip("._") or f"usb_{info['name']}"
    )

    candidate = os.path.join(MOUNT_ROOT, base)
    if usable(candidate):
        return candidate
    for n in range(2, 100):
        alt = f"{candidate}_{n}"
        if usable(alt):
            return alt
    raise UsbMountError(f"Could not find a free mount point under {MOUNT_ROOT}")


def _ensure_mount_point(mp: str, device: Optional[str] = None) -> None:
    """Create/secure the mount point directory as root:root 0555 (idempotent).

    The placeholder must never be writable by the service user (or anyone
    else) when the USB disk is absent; a missing disk must fail with a clear
    unavailable error, not silently create files on the root filesystem.
    """
    if not os.path.isdir(mp):
        result = _run_privileged(["mkdir", "-p", mp], device=device)
        if result.returncode != 0:
            raise UsbMountError(f"Cannot create {mp}: {(result.stderr or '').strip()}")
    try:
        if os.geteuid() == 0:
            os.chown(mp, 0, 0)
            os.chmod(mp, MOUNT_POINT_MODE)
        elif device is not None:
            chown_res = _run_privileged(["chown", "root:root", mp], device=device)
            if chown_res.returncode != 0:
                raise UsbMountError(f"Cannot secure {mp}: {(chown_res.stderr or chown_res.stdout or '').strip()}")
            chmod_res = _run_privileged(["chmod", f"{MOUNT_POINT_MODE:04o}", mp], device=device)
            if chmod_res.returncode != 0:
                raise UsbMountError(f"Cannot secure {mp}: {(chmod_res.stderr or chmod_res.stdout or '').strip()}")
    except OSError as exc:
        raise UsbMountError(f"Cannot secure {mp}: {exc}") from exc


def _fstab_entry(info: dict, mountpoint: str) -> str:
    fstype = info["fstype"]
    passno = _FSCK_PASS.get(fstype, 0)
    return f"{_fstab_what(info)} {mountpoint} {fstype} {FSTAB_OPTIONS} 0 {passno}"


def _systemd_path_escape(path: str) -> str:
    """systemd-escape a mount point path for `<name>.mount`/`.automount`."""
    raw = (path or "").strip("/")
    out = []
    for ch in raw:
        if ch == "/":
            out.append("-")
        elif ch == "-":
            out.append("\\x2d")
        elif ch.isalnum() or ch in ":_.\\":
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}")
    return "".join(out)


def _mount_unit(mountpoint: str) -> str:
    return f"{_systemd_path_escape(mountpoint)}.mount"


def _automount_unit(mountpoint: str) -> str:
    return f"{_systemd_path_escape(mountpoint)}.automount"


def _real_mount_points() -> dict[str, str]:
    """Map of actual (non-autofs) mount point -> filesystem type."""
    out: dict[str, str] = {}
    try:
        with open("/proc/self/mountinfo") as f:
            for row in f.read().splitlines():
                fields = row.split()
                if len(fields) < 5:
                    continue
                sep = fields.index("-") if "-" in fields else -1
                if sep < 0 or sep + 1 >= len(fields):
                    continue
                mountpoint = fields[4]
                fstype = fields[sep + 1]
                if fstype in ("autofs", "autofs4"):
                    continue
                out[mountpoint] = fstype
    except OSError:
        logger.debug("Could not read /proc/self/mountinfo", exc_info=True)
    return out


def _has_real_mount(mountpoint: str) -> bool:
    return mountpoint in _real_mount_points()


def _reload_systemd(device: Optional[str] = None) -> None:
    """Reload systemd so new/changed fstab automount units take effect."""
    if FSTAB_PATH != "/etc/fstab":
        return
    result = _run_privileged(["systemctl", "daemon-reload"], device=device)
    if result.returncode != 0:
        logger.warning("systemctl daemon-reload failed: %s", (result.stderr or result.stdout or "").strip())


def _activate_automount(mountpoint: str, device: str, timeout: float = 12.0) -> bool:
    """Start the fstab-generated automount unit and trigger a real mount.

    Returns True when a real (non-autofs) filesystem is mounted at the path.
    """
    if FSTAB_PATH != "/etc/fstab":
        return False
    _run_privileged(["systemctl", "start", _automount_unit(mountpoint)], device=device)
    # Accessing the path triggers the automount; if the disk is absent systemd
    # times out and the path stays an autofs placeholder (no root-fs fallback).
    deadline = time.time() + timeout
    try:
        os.stat(mountpoint)
    except OSError:
        logger.debug("automount trigger access to %s failed", mountpoint, exc_info=True)
    while time.time() < deadline:
        if _has_real_mount(mountpoint):
            return True
        time.sleep(0.1)
    return _has_real_mount(mountpoint)


def _deactivate_automount(mountpoint: str, device: Optional[str] = None) -> None:
    if FSTAB_PATH != "/etc/fstab":
        return
    for unit in (_automount_unit(mountpoint), _mount_unit(mountpoint)):
        result = _run_privileged(["systemctl", "stop", unit], device=device)
        if result.returncode != 0:
            logger.debug("systemctl stop %s returned %s", unit, result.returncode)


# ── Public operations ───────────────────────────────────────────────────────


def mount_usb(device: str, folder: Optional[str] = None) -> dict:
    """Mount a USB partition persistently (fstab entry with nofail).

    The path is stable across cycles: the last mount point used for this
    partition (keyed by PARTUUID/UUID) is reused when free; an explicit
    `folder` name overrides it and becomes the remembered path.
    """
    info = _resolve_device(device)
    if not info["fstype"]:
        raise UsbMountError(f"{info['device']} has no filesystem")
    if info["fstype"] not in MOUNTABLE_FSTYPES:
        raise UsbMountError(
            f"Filesystem '{info['fstype']}' on {info['device']} is not supported "
            f"(supported: {', '.join(sorted(MOUNTABLE_FSTYPES))})"
        )

    key = _unit_key(info)
    remembered = _load_memory().get(key, "") if key else ""

    mountpoint = info["mountpoint"] or _mount_point_for(
        info,
        preferred=remembered or None,
        folder=folder,
    )

    # Upsert the managed fstab entry (dedupe any line referencing this unit).
    # When the partition has a PARTUUID we also drop pre-existing lines that
    # reference its filesystem UUID at *any* mount point — leaving them would
    # create duplicate boot-time mounts of the same partition, and a manual
    # line without nofail could block boot.
    unscoped = bool(info["partuuid"])
    lines = _read_fstab()
    kept, entries = _split_managed(lines)
    entries = [
        e
        for e in entries
        if not _line_matches_device(
            e, info["partuuid"], info["uuid"], info["device"], mountpoint, unscoped_uuid=unscoped
        )
    ]
    kept = [
        l
        for l in kept
        if not (
            l.strip()
            and not l.strip().startswith("#")
            and _line_matches_device(
                l.strip(), info["partuuid"], info["uuid"], info["device"], mountpoint, unscoped_uuid=unscoped
            )
        )
    ]
    entries.append(_fstab_entry(info, mountpoint))
    if not info["mountpoint"]:
        _ensure_mount_point(mountpoint, info["device"])
    _write_fstab(_render_fstab(kept, entries))
    _reload_systemd(info["device"])

    if not info["mountpoint"]:
        mounted_by_systemd = _activate_automount(mountpoint, info["device"])
        if not mounted_by_systemd:
            if FSTAB_PATH == "/etc/fstab":
                raise UsbMountError(
                    f"Could not auto-mount {info['device']} at {mountpoint} "
                    "(disk unavailable or systemd automount failed)"
                )
            # Redirected fstab (tests/dev): mount explicitly using the device.
            result = _run_checked(["mount", "-o", "defaults", info["device"], mountpoint], device=info["device"])
        logger.info("Mounted %s at %s (persistent, automount)", info["device"], mountpoint)

    # Remember the path (also for already-mounted/boot-time mounts) so future
    # cycles reuse it instead of creating new numbered folders.
    _remember(
        key,
        mountpoint,
        label=info.get("label", ""),
        fstype=info.get("fstype", ""),
        status="mounted",
    )

    return {
        "ok": True,
        "device": info["device"],
        "mountpoint": mountpoint,
        "fstype": info["fstype"],
        "already_mounted": bool(info["mountpoint"]),
        "persistent": True,
    }


def unmount_usb(device: str) -> dict:
    """Unmount a USB partition and remove its fstab entries (permanent)."""
    info = _resolve_device(device)
    mountpoint = info["mountpoint"]
    lazy = False

    if mountpoint:
        # Prevent unmount while a backup job is using this mount point (eject-safe)
        try:
            from backend.services import backup_jobs, backup_store
            status = backup_jobs.status()
            def _dest_under_mountpoint(sched_id: str) -> bool:
                sched = backup_store.find_schedule(sched_id)
                if not sched:
                    return False
                dest = os.path.realpath(sched.get("destination") or "")
                try:
                    return os.path.commonpath([dest, mountpoint]) == mountpoint or dest == mountpoint
                except ValueError:
                    return False
            if status["running"]:
                op = status["op"]
                if op and _dest_under_mountpoint(op.get("schedule_id", "")):
                    raise UsbMountError(f"Cannot unmount {mountpoint}: backup job {op.get('op_id')} is running")
            for q in status["queue"]:
                if _dest_under_mountpoint(q.get("schedule_id", "")):
                    raise UsbMountError(f"Cannot unmount {mountpoint}: backup job {q.get('op_id')} is queued")
        except Exception:
            # Best-effort: do not fail unmount if backup check is unavailable
            logger.debug("Backup safety check skipped for %s", mountpoint, exc_info=True)

        _deactivate_automount(mountpoint, info["device"])
        # Sync filesystem before unmount for safe eject
        try:
            _run_checked(["sync"], timeout=5)
        except UsbMountError:
            logger.warning("sync command failed before unmounting %s", mountpoint)
        result = _run_privileged(["umount", mountpoint], device=info["device"])
        if result.returncode != 0:
            # Retry lazily (defers the actual unmount until no process uses it).
            result = _run_checked(["umount", "-l", mountpoint], device=info["device"])
            lazy = True
        # Wait for the entry to actually leave /proc/mounts (lazy unmounts
        # linger until the last file handle closes) so an immediate remount
        # reuses the same path instead of picking a new numbered one.
        deadline = time.time() + 5
        while mountpoint in _current_mount_points() and time.time() < deadline:
            time.sleep(0.2)
        logger.info("Unmounted %s from %s%s", info["device"], mountpoint, " (lazy)" if lazy else "")

    # Remove every fstab line referencing this partition.
    lines = _read_fstab()
    kept, entries = _split_managed(lines)
    before = len(entries) + sum(1 for l in kept if l.strip() and not l.strip().startswith("#"))
    entries = [
        e for e in entries if not _line_matches_device(e, info["partuuid"], info["uuid"], info["device"], mountpoint)
    ]
    kept = [
        l
        for l in kept
        if not (
            l.strip()
            and not l.strip().startswith("#")
            and _line_matches_device(l.strip(), info["partuuid"], info["uuid"], info["device"], mountpoint)
        )
    ]
    after = len(entries) + sum(1 for l in kept if l.strip() and not l.strip().startswith("#"))
    removed = before - after

    if removed:
        _write_fstab(_render_fstab(kept, entries))
        _reload_systemd(info["device"])

    # Best-effort cleanup of the now-empty directory (never touches data), so
    # /mnt does not accumulate stale folders; it is recreated on next mount.
    if mountpoint and os.path.isdir(mountpoint):
        try:
            if not os.listdir(mountpoint):
                result = _run_privileged(["rmdir", mountpoint], device=info["device"])
                if result.returncode == 0:
                    logger.info("Removed empty mount point %s", mountpoint)
        except OSError:
            pass  # intentional: a failure here must not break the caller

    key = _unit_key(info)
    if key:
        _remember(
            key,
            mountpoint or _load_memory().get(key, ""),
            label=info.get("label", ""),
            fstype=info.get("fstype", ""),
            status="ejected",
        )

    return {
        "ok": True,
        "device": info["device"],
        "mountpoint": mountpoint,
        "was_mounted": bool(mountpoint),
        "lazy_unmount": lazy,
        "fstab_entries_removed": removed,
        "ejected": True,
    }


def _line_matches_key(line: str, key: str, mountpoint: str = "") -> bool:
    if not line.strip() or line.strip().startswith("#"):
        return False
    fields = line.split()
    if len(fields) < 2:
        return False
    what = fields[0]
    if key and what.lower() == key.lower():
        return True
    if mountpoint and fields[1] == mountpoint:
        return True
    return False


def forget_volume(key: str, mountpoint: str = "", device: str = "") -> dict:
    """Forget a remembered volume by key/path (works even when disconnected)."""
    if not key and not mountpoint:
        raise UsbMountError("Volume key or mountpoint is required")
    if mountpoint and _has_real_mount(mountpoint):
        raise UsbMountError(f"Unmount {mountpoint} before forgetting it")
    remembered = _load_memory().get(key, "") if key else ""
    path = mountpoint or remembered
    lines = _read_fstab()
    kept, entries = _split_managed(lines)
    before = len(entries) + sum(1 for l in kept if l.strip() and not l.strip().startswith("#"))
    entries = [e for e in entries if not _line_matches_key(e, key, path)]
    kept = [l for l in kept if not _line_matches_key(l, key, path)]
    after = len(entries) + sum(1 for l in kept if l.strip() and not l.strip().startswith("#"))
    removed = before - after
    if removed:
        _write_fstab(_render_fstab(kept, entries))
        _reload_systemd(device or None)
    if path:
        _deactivate_automount(path, device or None)
    if key:
        forget_mountpoint(key)
    if path and os.path.isdir(path):
        try:
            if not os.listdir(path):
                _run_privileged(["rmdir", path], device=device or None)
        except OSError:
            logger.debug("Could not remove empty mount point %s", path, exc_info=True)
    return {
        "ok": True,
        "forgotten": key,
        "mountpoint": path,
        "fstab_entries_removed": removed,
    }


def forget_usb(device: str) -> dict:
    """Forget a remembered volume: remove fstab entries and registry memory.

    Refuses while the volume is still mounted (unmount/eject first).
    """
    info = _resolve_device(device)
    if info.get("mountpoint"):
        raise UsbMountError(f"Unmount {info['device']} before forgetting it")
    key = _unit_key(info)
    result = forget_volume(key, _load_memory().get(key, "") if key else "", info["device"])
    result["device"] = info["device"]
    return result
