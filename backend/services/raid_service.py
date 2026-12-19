"""EthOS NAS — mdadm RAID status (read-only).

Parses ``/proc/mdstat`` — world-readable, so the service user can report array
state without root and without invoking ``mdadm``. ``mdadm --detail`` would add
per-disk SMART/error counters but needs root; the panel only promises state +
per-member status (issue #143 F-04), which mdstat carries:

    md0 : active raid1 sda2[0] sdb2[1]
          195310144 blocks super 1.2 [2/2] [UU]

Member flags in parentheses: ``(S)`` spare, ``(F)`` faulty, ``(W)``
write-mostly. The ``[n/m] [flags]`` pair on the detail line gives active vs
total disks and per-slot health (``U`` usable, ``_`` faulty/removed).

The parser is a pure function of the file text so tests never touch /proc.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Optional

logger = logging.getLogger("ethos-nas.services.raid_service")

MDSTAT_PATH = Path("/proc/mdstat")

# ``md0 : active raid1 sda2[0] sdb2[1](S)`` — name, then the rest of the line.
_ARRAY_RE = re.compile(r"^(?P<name>[A-Za-z0-9_-]+)\s*:\s*(?P<rest>.*)$")
# One member token: ``sda2``, optional ``[slot]`` and optional ``(FLAG)`` flags.
_MEMBER_RE = re.compile(
    r"^(?P<device>[A-Za-z0-9_.:/-]+)"
    r"(?:\[(?P<slot>\d+|[SFW_])\])?"
    r"(?:\((?P<flags>[SFW_])\))?$"
)
# Detail line: ``195310144 blocks [2/2] [UU]`` (super/chunk/resync tokens ignored).
_BLOCKS_RE = re.compile(r"^(?P<blocks>\d+)\s+blocks\b")
_DISK_COUNT_RE = re.compile(r"\[(?P<active>\d+)/(?P<total>\d+)\]")
_STATUS_FLAGS_RE = re.compile(r"\[(?P<flags>[U_ ]+)\]\s*$")

_ROLE_BY_FLAG = {"S": "spare", "F": "faulty", "W": "write-mostly", "_": "removed"}


def _parse_member(token: str) -> Optional[dict]:
    """Turn one mdstat member token into ``{device, slot, role}`` or None."""
    match = _MEMBER_RE.match(token.strip())
    if not match:
        return None
    slot = match.group("slot")
    flag = match.group("flags")
    # A letter inside the brackets (``[S]``/``[F]``) is a role marker too.
    if slot and not slot.isdigit():
        flag = flag or slot
    return {
        "device": match.group("device"),
        "slot": int(slot) if slot and slot.isdigit() else None,
        "role": _ROLE_BY_FLAG.get(flag, "active") if flag else "active",
    }


def parse_mdstat(text: str) -> list[dict]:
    """Parse /proc/mdstat content into a list of array dicts.

    Never raises on malformed input — unparseable lines are skipped and logged.
    """
    arrays: list[dict] = []
    current: Optional[dict] = None

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if line.startswith(("Personalities", "unused devices")):
            current = None
            continue

        if not line[0].isspace():
            # New array header line.
            match = _ARRAY_RE.match(line)
            if not match:
                logger.debug("mdstat: skipping unparseable line %r", line)
                current = None
                continue
            rest = match.group("rest").split()
            state = "inactive"
            level = ""
            members: list[str] = []
            for token in rest:
                low = token.lower()
                if low in ("active", "inactive"):
                    state = low
                elif low.startswith("raid"):
                    level = low
                else:
                    members.append(token)
            current = {
                "name": match.group("name"),
                "state": state,
                "level": level,
                "blocks": None,
                "size_bytes": None,
                "active_disks": None,
                "total_disks": None,
                "status_flags": "",
                "members": [],
            }
            arrays.append(current)
            for token in members:
                member = _parse_member(token)
                if member:
                    current["members"].append(member)
            continue

        # Indented continuation line — detail of the array above it.
        if current is None:
            continue
        stripped = line.strip()
        blocks_match = _BLOCKS_RE.match(stripped)
        if not blocks_match:
            continue
        blocks = int(blocks_match.group("blocks"))
        current["blocks"] = blocks
        current["size_bytes"] = blocks * 1024  # mdstat blocks are 1 KiB
        counts = _DISK_COUNT_RE.search(stripped)
        if counts:
            current["active_disks"] = int(counts.group("active"))
            current["total_disks"] = int(counts.group("total"))
        flags = _STATUS_FLAGS_RE.search(stripped)
        if flags:
            current["status_flags"] = flags.group("flags").strip()

    for array in arrays:
        array["degraded"] = _is_degraded(array)
    return arrays


def _is_degraded(array: dict) -> bool:
    """An active array is degraded when a slot is faulty/removed or a member
    is flagged faulty, or mdstat reports fewer active than total disks."""
    if array["state"] != "active":
        return False
    if any(member["role"] == "faulty" for member in array["members"]):
        return True
    flags = array["status_flags"]
    if "_" in flags:
        return True
    active, total = array["active_disks"], array["total_disks"]
    if active is not None and total is not None and active < total:
        return True
    return False


def get_raid_status(mdstat_path: Path = MDSTAT_PATH) -> dict:
    """Current mdadm RAID status. Graceful when md/RAID is absent.

    ``mdstat_available`` is false when /proc/mdstat cannot be read (no md
    driver, container without /proc); ``arrays`` is then empty and the UI shows
    its empty state instead of an error.
    """
    mdadm_installed = shutil.which("mdadm") is not None
    try:
        text = mdstat_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.debug("mdstat unreadable (%s) — reporting no arrays", exc)
        return {
            "mdadm_installed": mdadm_installed,
            "mdstat_available": False,
            "arrays": [],
            "total": 0,
        }
    arrays = parse_mdstat(text)
    return {
        "mdadm_installed": mdadm_installed,
        "mdstat_available": True,
        "arrays": arrays,
        "total": len(arrays),
    }
