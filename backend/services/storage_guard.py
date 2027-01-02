"""Guard against writing to a USB volume that is not actually mounted.

An unmounted mount point (e.g. /mnt/SharedDrive after a USB disk is
unplugged) is just an empty directory on the root filesystem.  Passing a path
through path_scope is not enough: writes would silently land on the root
filesystem.  This module verifies, using /proc/self/mountinfo, that every path
beneath a managed USB mount point is covered by a real (non-autofs) mount of
the expected partition (PARTUUID/UUID from fstab or usb_mounts.json).

The kernel-level `x-systemd.automount` fstab option protects the mount point
for every process; this guard gives EthOS API callers a clear, structured
error (`volume_unmounted` / `volume_mismatch`) instead of a generic EACCES or
an empty directory listing.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Iterable, Optional

from backend.config import settings

logger = logging.getLogger("ethos-nas.services.storage_guard")

FSTAB_PATH = "/etc/fstab"
MOUNTINFO_PATH = "/proc/self/mountinfo"
MANAGED_BEGIN = "# >>> EthOS NAS USB mounts (managed by the Storage app)"
MANAGED_END = "# <<< EthOS NAS USB mounts"
PROTECTED_ROOTS = ("/mnt", "/media")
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
VOLUME_UNMOUNTED = "volume_unmounted"
VOLUME_MISMATCH = "volume_mismatch"


class StorageUnavailableError(Exception):
    """A managed mount point is not backed by its real USB volume."""

    def __init__(self, code: str, message: str, path: str = "", mountpoint: str = "", status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path
        self.mountpoint = mountpoint
        self.status_code = status_code


@dataclass(frozen=True)
class MountInfo:
    mountpoint: str
    fstype: str
    source: str
    major_minor: str = ""

    @property
    def is_autofs(self) -> bool:
        return self.fstype in ("autofs", "autofs4")


@dataclass(frozen=True)
class ManagedVolume:
    mountpoint: str
    source_key: str
    source_value: str
    fstype: str = ""

    @property
    def device_path(self) -> str:
        if self.source_key == "PARTUUID":
            return f"/dev/disk/by-partuuid/{self.source_value}"
        if self.source_key == "UUID":
            return f"/dev/disk/by-uuid/{self.source_value}"
        return self.source_value


def _under(path: str, root: str) -> bool:
    root = root.rstrip(os.sep) or root
    return path == root or path.startswith(root + os.sep)


def _unescape_mountinfo(value: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as octal sequences.
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def parse_mountinfo(text: str) -> list[MountInfo]:
    entries: list[MountInfo] = []
    for row in text.splitlines():
        fields = row.split()
        if len(fields) < 5 or "-" not in fields:
            continue
        sep = fields.index("-")
        if sep + 2 >= len(fields):
            continue
        entries.append(
            MountInfo(
                mountpoint=_unescape_mountinfo(fields[4]),
                fstype=fields[sep + 1],
                source=_unescape_mountinfo(fields[sep + 2]),
                major_minor=fields[2] if len(fields) > 2 else "",
            )
        )
    return entries


def _parse_fstab_source(source: str, volume_fstype: str) -> Optional[tuple[str, str]]:
    lowered = source.lower()
    if lowered.startswith("partuuid="):
        return "PARTUUID", source.split("=", 1)[1]
    if lowered.startswith("uuid="):
        return "UUID", source.split("=", 1)[1]
    if source.startswith("/dev/"):
        return "DEVICE", source
    return None


def _is_protected_mountpoint(path: str) -> bool:
    return any(_under(path, root) and path != root for root in PROTECTED_ROOTS)


def parse_fstab_volumes(lines: Iterable[str]) -> list[ManagedVolume]:
    """Managed USB volumes from fstab entries under /mnt or /media."""
    volumes: list[ManagedVolume] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 3:
            continue
        what, where, fstype = fields[0], fields[1], fields[2]
        if not _is_protected_mountpoint(where):
            continue
        if fstype not in MOUNTABLE_FSTYPES:
            continue
        parsed = _parse_fstab_source(what, fstype)
        if not parsed:
            continue
        key, value = parsed
        marker = (where, key, value.lower())
        if marker in seen:
            continue
        seen.add(marker)
        volumes.append(ManagedVolume(mountpoint=where, source_key=key, source_value=value, fstype=fstype))
    return volumes


def _state_path() -> str:
    return os.path.join(str(settings.DATA_DIR), "usb_mounts.json")


def parse_memory_volumes(memory: dict) -> list[ManagedVolume]:
    """Remembered mount points from usb_mounts.json (legacy map or v2 registry)."""
    volumes: list[ManagedVolume] = []
    if not isinstance(memory, dict):
        return volumes
    raw: dict = memory
    if isinstance(memory.get("volumes"), dict):
        raw = memory["volumes"]
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, dict):
            value = value.get("path")
        if not isinstance(value, str):
            continue
        mountpoint = value.strip()
        if not _is_protected_mountpoint(mountpoint):
            continue
        if key.upper().startswith("PARTUUID="):
            volumes.append(
                ManagedVolume(mountpoint=mountpoint, source_key="PARTUUID", source_value=key.split("=", 1)[1])
            )
        elif key.upper().startswith("UUID="):
            volumes.append(ManagedVolume(mountpoint=mountpoint, source_key="UUID", source_value=key.split("=", 1)[1]))
    return volumes


def _read_fstab_lines(fstab_path: str) -> list[str]:
    try:
        with open(fstab_path, "r", encoding="utf-8") as handle:
            return handle.read().splitlines()
    except OSError:
        logger.debug("Could not read fstab %s", fstab_path, exc_info=True)
        return []


def _read_memory(state_path: str) -> dict:
    try:
        import json

        with open(state_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        logger.debug("Could not read USB mount memory %s", state_path, exc_info=True)
        return {}


def load_managed_volumes(fstab_path: Optional[str] = None, state_path: Optional[str] = None) -> list[ManagedVolume]:
    fstab_lines = _read_fstab_lines(fstab_path or FSTAB_PATH)
    volumes = parse_fstab_volumes(fstab_lines)
    memory = _read_memory(state_path or _state_path())
    for volume in parse_memory_volumes(memory):
        if not any(v.mountpoint == volume.mountpoint for v in volumes):
            volumes.append(volume)
    return volumes


def load_mountinfo(mountinfo_path: Optional[str] = None) -> list[MountInfo]:
    try:
        with open(mountinfo_path or MOUNTINFO_PATH, "r", encoding="utf-8") as handle:
            return parse_mountinfo(handle.read())
    except OSError:
        logger.warning("Could not read mountinfo %s", mountinfo_path or MOUNTINFO_PATH, exc_info=True)
        return []


def _covering_mount(path: str, entries: list[MountInfo]) -> Optional[MountInfo]:
    matches = [entry for entry in entries if _under(path, entry.mountpoint)]
    if not matches:
        return None
    longest = max(len(entry.mountpoint.rstrip(os.sep)) for entry in matches)
    candidates = [entry for entry in matches if len(entry.mountpoint.rstrip(os.sep)) == longest]
    # When autofs and its triggered real mount share a mount point, prefer the
    # real filesystem; if only autofs is present the disk is unavailable.
    for candidate in candidates:
        if not candidate.is_autofs:
            return candidate
    return candidates[0]


def _volume_for_path(path: str, volumes: list[ManagedVolume]) -> Optional[ManagedVolume]:
    matches = [volume for volume in volumes if _under(path, volume.mountpoint)]
    if not matches:
        return None
    return max(matches, key=lambda volume: len(volume.mountpoint.rstrip(os.sep)))


def _device_aliases(volume: ManagedVolume) -> set[str]:
    aliases: set[str] = set()
    if volume.source_key in ("PARTUUID", "UUID"):
        link = volume.device_path
        if os.path.exists(link):
            aliases.add(os.path.realpath(link))
    elif volume.source_key == "DEVICE" and volume.source_value.startswith("/dev/"):
        aliases.add(os.path.realpath(volume.source_value))
    return aliases


def _source_matches(volume: ManagedVolume, source: str) -> bool:
    """Compare mountinfo's mount source with the expected USB partition."""
    aliases = _device_aliases(volume)
    if not aliases:
        return False
    real_source = os.path.realpath(source) if source.startswith("/dev/") else source
    if real_source in aliases:
        return True
    # mountinfo may report a different alias (e.g. /dev/disk/by-*); compare
    # canonical kernel names as a fallback.
    return any(os.path.basename(real_source) == os.path.basename(alias) for alias in aliases)


def check_path(
    path: str,
    *,
    volumes: Optional[list[ManagedVolume]] = None,
    mountinfo: Optional[list[MountInfo]] = None,
    mountinfo_path: Optional[str] = None,
    fstab_path: Optional[str] = None,
    state_path: Optional[str] = None,
    resolve_devices: bool = True,
) -> Optional[StorageUnavailableError]:
    """Return a StorageUnavailableError when `path` is unsafe, else None.

    Paths outside managed mount points are allowed. For a managed path the
    covering mount must be a real mount located at the managed mount point and
    its source device must match the expected PARTUUID/UUID. Symlink targets
    escaping to another filesystem are rejected as mismatch.
    """
    if not path or not isinstance(path, str):
        return None
    abs_path = os.path.abspath(os.path.expanduser(path))
    real_path = os.path.realpath(abs_path)
    if volumes is None:
        volumes = load_managed_volumes(fstab_path=fstab_path, state_path=state_path)
    if mountinfo is None:
        mountinfo = load_mountinfo(mountinfo_path)
    if not volumes:
        return None

    volume = _volume_for_path(abs_path, volumes)
    if volume is None:
        volume = _volume_for_path(real_path, volumes)
    if volume is None:
        return None

    # A symlink inside a managed volume that points outside its mount point is
    # never a valid storage access.
    if real_path != abs_path and not _under(real_path, volume.mountpoint):
        return StorageUnavailableError(
            VOLUME_MISMATCH,
            f"Volume {volume.mountpoint} path resolves outside the mounted disk",
            path=abs_path,
            mountpoint=volume.mountpoint,
        )

    covering = _covering_mount(abs_path, mountinfo)
    if covering is None:
        return StorageUnavailableError(
            VOLUME_UNMOUNTED,
            f"Volume {volume.mountpoint} is not mounted — connect the USB disk or check Storage",
            path=abs_path,
            mountpoint=volume.mountpoint,
        )
    if covering.is_autofs:
        return StorageUnavailableError(
            VOLUME_UNMOUNTED,
            f"Volume {volume.mountpoint} is not mounted — connect the USB disk or check Storage",
            path=abs_path,
            mountpoint=volume.mountpoint,
        )
    if covering.mountpoint != volume.mountpoint:
        return StorageUnavailableError(
            VOLUME_UNMOUNTED,
            f"Volume {volume.mountpoint} is not mounted — connect the USB disk or check Storage",
            path=abs_path,
            mountpoint=volume.mountpoint,
        )
    if resolve_devices and not _source_matches(volume, covering.source):
        return StorageUnavailableError(
            VOLUME_MISMATCH,
            f"Volume {volume.mountpoint} has a different disk mounted (expected {volume.source_key} {volume.source_value})",
            path=abs_path,
            mountpoint=volume.mountpoint,
        )
    if not resolve_devices:
        # Tests may inject a pre-validated mount source.
        expected = getattr(volume, "expected_source", "")
        if expected and covering.source != expected:
            return StorageUnavailableError(
                VOLUME_MISMATCH,
                f"Volume {volume.mountpoint} has a different disk mounted",
                path=abs_path,
                mountpoint=volume.mountpoint,
            )
    return None


def ensure_accessible(path: str) -> None:
    """Raise StorageUnavailableError if `path` is on an unavailable volume."""
    error = check_path(path)
    if error is not None:
        logger.warning("Blocked storage access (%s): %s", error.code, error.message)
        raise error
