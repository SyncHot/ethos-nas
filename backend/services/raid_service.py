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

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.raid_service")

MDSTAT_PATH = Path("/proc/mdstat")
_SPARE_STORE_PATH = Path(settings.DATA_DIR) / "raid_spare.json"

# Root helper installed by setup_scripts/setup_service.sh (issue #515). The
# sudoers rule is argument-free — the helper reads one strict JSON request on
# stdin and validates every md/disk path itself. Never pass shell strings.
RAID_HELPER_PATH = Path("/usr/local/bin/ethos-raid")
_HELPER_TIMEOUT_SECONDS = 330  # mdadm --create can take minutes; helper caps at 300 s

# /dev/md0 … /dev/md15 — the only array names the helper will ever touch.
_MD_RE = re.compile(r"^/dev/md(?:[0-9]|1[0-5])$")
# Block devices that may become RAID members (same allowlist as the helper).
_DISK_RE = re.compile(
    r"^/dev/(?:sd[a-z][0-9]*|hd[a-z][0-9]*|vd[a-z][0-9]*"
    r"|nvme[0-9]+n[0-9]+(?:p[0-9]+)?|mmcblk[0-9]+(?:p[0-9]+)?)$"
)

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
_SYNC_RE = re.compile(r"(?P<action>recover|resync|reshape|check)\s*=\s*(?P<percent>[\d\.]+)%")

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
                "sync_percent": None,
                "sync_action": None,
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
        if blocks_match:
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
        else:
            # Try to parse sync/recover/reshape progress from mdstat continuation lines
            sync_match = _SYNC_RE.search(stripped)
            if sync_match:
                current["sync_percent"] = float(sync_match.group("percent"))
                current["sync_action"] = sync_match.group("action")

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


class RaidHelperError(RuntimeError):
    """The ethos-raid helper failed. ``code`` mirrors the helper exit code."""

    def __init__(self, message: str, code: int = 4):
        super().__init__(message)
        self.code = code


def normalize_md(value: str) -> str:
    """Accept ``md0`` or ``/dev/md0``; return the canonical ``/dev/mdN`` path.

    Raises ValueError for anything outside the /dev/md0-15 allowlist — the same
    bound the root helper enforces, checked here so bad input fails fast with a
    clean 422 instead of a helper round-trip.
    """
    text = (value or "").strip()
    if text and not text.startswith("/"):
        text = f"/dev/{text}"
    if not _MD_RE.match(text):
        raise ValueError(f"invalid RAID array name: {value!r}")
    return text


def _run_helper(request: dict) -> dict:
    """Invoke the ethos-raid root helper with one JSON request on stdin.

    Argument-list subprocess only — never ``shell=True``, never direct mdadm.
    The service runs as the unprivileged ethos-nas user, so the call goes
    through ``sudo -n`` (exact argument-free sudoers rule, issue #515).
    """
    cmd = [str(RAID_HELPER_PATH)]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, JSON on stdin, no shell
            cmd,
            input=json.dumps(request, separators=(",", ":")),
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        logger.error("ethos-raid helper timed out after %ss", _HELPER_TIMEOUT_SECONDS)
        raise RaidHelperError("RAID helper timed out", code=4) from None
    except OSError as exc:
        logger.error("could not run ethos-raid helper: %s", exc, exc_info=True)
        raise RaidHelperError(f"could not run RAID helper: {exc.strerror or exc}", code=4) from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:] or f"exit code {proc.returncode}"
        logger.error("ethos-raid helper failed (rc=%s): %s", proc.returncode, detail)
        raise RaidHelperError(detail, code=proc.returncode)
    try:
        return json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        logger.error("ethos-raid helper returned non-JSON output", exc_info=True)
        raise RaidHelperError("RAID helper returned an invalid response", code=4) from None


def create_raid1(md: str, disks: list[str]) -> dict:
    """Create a RAID1 array through the root helper. Validates paths first."""
    md_path = normalize_md(md)
    if not isinstance(disks, list) or len(disks) < 2:
        raise ValueError("disks must be a list of at least 2 device paths")
    for disk in disks:
        if not isinstance(disk, str) or not _DISK_RE.match(disk):
            raise ValueError(f"invalid disk device path: {disk!r}")
    result = _run_helper({"action": "create", "md": md_path, "level": 1, "disks": list(disks)})
    logger.info("created RAID1 array %s from %s", md_path, ", ".join(disks))
    return result


def stop_array(md: str) -> dict:
    """Stop (delete) a RAID array through the root helper."""
    md_path = normalize_md(md)
    result = _run_helper({"action": "stop", "md": md_path})
    logger.info("stopped RAID array %s", md_path)
    return result


def add_member(md: str, disks: list[str]) -> dict:
    """Add disks to an existing RAID array (hot spare engagement)."""
    md_path = normalize_md(md)
    if not isinstance(disks, list) or len(disks) < 1:
        raise ValueError("disks must be a list of at least 1 device path")
    for disk in disks:
        if not isinstance(disk, str) or not _DISK_RE.match(disk):
            raise ValueError(f"invalid disk device path: {disk!r}")
    result = _run_helper({"action": "add", "md": md_path, "disks": list(disks)})
    logger.info("added disks %s to RAID array %s", ", ".join(disks), md_path)
    return result


def remove_member(md: str, disks: list[str]) -> dict:
    """Remove disks from an existing RAID array (faulty member replacement)."""
    md_path = normalize_md(md)
    if not isinstance(disks, list) or len(disks) < 1:
        raise ValueError("disks must be a list of at least 1 device path")
    for disk in disks:
        if not isinstance(disk, str) or not _DISK_RE.match(disk):
            raise ValueError(f"invalid disk device path: {disk!r}")
    result = _run_helper({"action": "remove", "md": md_path, "disks": list(disks)})
    logger.info("removed disks %s from RAID array %s", ", ".join(disks), md_path)
    return result


def grow_raid(md: str, level: int, raid_devices: int) -> dict:
    """Grow/reshape a RAID array through the root helper."""
    md_path = normalize_md(md)
    if not isinstance(level, int) or level < 1:
        raise ValueError("level must be an integer >= 1")
    if not isinstance(raid_devices, int) or raid_devices < 1:
        raise ValueError("raid_devices must be an integer >= 1")
    result = _run_helper({"action": "grow", "md": md_path, "level": level, "raid_devices": raid_devices})
    logger.info("grew RAID array %s to level %s with %s devices", md_path, level, raid_devices)
    return result


# ── mdadm --detail parsing (per-member health, issue #516) ───────────────────

_DETAIL_STATE_RE = re.compile(r"^\s*State\s*:\s*(?P<state>.+?)\s*$", re.MULTILINE)
_DETAIL_LEVEL_RE = re.compile(r"^\s*Raid Level\s*:\s*(?P<level>\S+)", re.MULTILINE)
# Member table row: ``0  8  2  0  active sync  /dev/sda2`` — number, major,
# minor, raid device, free-text state, optional device. Spare rows have no
# raid-device slot and no device path.
_DETAIL_MEMBER_RE = re.compile(
    r"^\s*(?P<number>\d+)\s+(?P<major>\d+)\s+(?P<minor>\d+)"
    r"(?:\s+(?P<raid_device>\d+))?\s*(?P<rest>.*)$"
)


def parse_mdadm_detail(text: str) -> dict:
    """Parse ``mdadm --detail`` output into array state + per-member health.

    Pure function of the text so tests never need root or a real array. Member
    states follow mdadm's vocabulary (``active sync``, ``faulty removed``,
    ``spare disk``); ``healthy`` is True only for active members.
    """
    result: dict = {"state": "", "level": "", "members": []}
    if not text:
        return result
    state_match = _DETAIL_STATE_RE.search(text)
    if state_match:
        result["state"] = state_match.group("state").strip()
    level_match = _DETAIL_LEVEL_RE.search(text)
    if level_match:
        result["level"] = level_match.group("level").strip()

    in_table = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if "RaidDevice" in line and "State" in line:
            in_table = True
            continue
        if not in_table or not line.strip():
            continue
        match = _DETAIL_MEMBER_RE.match(line)
        if not match:
            in_table = False  # table ended (blank/other section)
            continue
        rest = match.group("rest").strip()
        device = None
        tokens = rest.split()
        if tokens and tokens[-1].startswith("/dev/"):
            device = tokens.pop()
        state_text = " ".join(tokens).strip()
        result["members"].append(
            {
                "number": int(match.group("number")),
                "major": int(match.group("major")),
                "minor": int(match.group("minor")),
                "raid_device": int(match.group("raid_device")) if match.group("raid_device") else None,
                "state": state_text,
                "device": device,
                "healthy": state_text.startswith("active"),
            }
        )
    return result


def array_detail(md: str) -> dict:
    """Per-member health of one array via the root helper (``mdadm --detail``)."""
    md_path = normalize_md(md)
    result = _run_helper({"action": "detail", "md": md_path})
    detail = parse_mdadm_detail(result.get("detail", ""))
    return {"md": md_path, **detail}


def _spare_store():
    return json_store.get(_SPARE_STORE_PATH, dict, version=1)


def get_spare_assignments(md: str) -> list[str]:
    md_path = normalize_md(md)
    store = _spare_store()
    data = store.load()
    return data.get(md_path, [])


def set_spare_assignments(md: str, disks: list[str]) -> list[str]:
    md_path = normalize_md(md)
    for disk in disks:
        if not isinstance(disk, str) or not _DISK_RE.match(disk):
            raise ValueError(f"invalid disk device path: {disk!r}")
    store = _spare_store()
    data = store.load()
    data[md_path] = list(disks)
    store.save(data)
    return data[md_path]


def check_degradation(mdstat_path: Path = MDSTAT_PATH) -> list[str]:
    """Notify about degraded arrays — one ``emit_event`` per array (deduped).

    Called from the RAID status read path so a degradation surfaces in the
    notification center without a separate timer; ``dedupe_key`` per array
    collapses repeats inside the dedupe window. Never raises.
    """
    try:
        try:
            text = mdstat_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        degraded = [a for a in parse_mdstat(text) if a.get("degraded")]
        if not degraded:
            return []
        from backend.services.notifications_service import emit_event

        names = []
        for array in degraded:
            name = array["name"]
            names.append(name)
            members = ", ".join(
                f"{m['device']}({m['role']})" for m in array.get("members", []) if m["role"] != "active"
            )
            emit_event(
                "warning",
                f"RAID array {name} degraded",
                f"Array /dev/{name} is running below full redundancy" + (f" — members: {members}" if members else ""),
                source="storage",
                dedupe_key=f"raid-degraded:{name}",
            )
            # Auto-rebuild using assigned hot spares
            try:
                spares = get_spare_assignments(name)
                if spares:
                    # Try first spare that is not already a member
                    member_devices = {m["device"] for m in array.get("members", [])}
                    candidate = None
                    for s in spares:
                        if s.split("/")[-1] not in member_devices:
                            candidate = s
                            break
                    if candidate:
                        try:
                            add_member(name, [candidate])
                            emit_event(
                                "success",
                                "Hot spare engaged",
                                f"Spare {candidate} added to /dev/{name} — rebuild started",
                                source="storage",
                                dedupe_key=f"raid-spare-engaged:{name}:{candidate}",
                            )
                            logger.info("Hot spare %s engaged for array %s", candidate, name)
                        except Exception as exc:
                            logger.error("Failed to engage hot spare for %s: %s", name, exc, exc_info=True)
            except Exception as exc:
                logger.error("Hot spare auto-rebuild check failed for %s: %s", name, exc, exc_info=True)
        logger.warning("degraded RAID arrays reported: %s", ", ".join(names))
        return names
    except Exception:  # noqa: BLE001 — notification path must never break reads
        logger.error("RAID degradation check failed", exc_info=True)
        return []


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
    check_degradation(mdstat_path)
    return {
        "mdadm_installed": mdadm_installed,
        "mdstat_available": True,
        "arrays": arrays,
        "total": len(arrays),
    }

# ── RAID scrub / consistency check ─────────────────────────────────────────
# Monthly read-only check (md/sync_action = check) + mismatch alerting.
# Store per-array last scrub result in DATA_DIR/raid_scrub.json.
from backend.config import settings
from backend.services import json_store

_SCRUB_STORE_PATH = settings.DATA_DIR / "raid_scrub.json"
def _scrub_default():
    return {"version": 1, "arrays": {}}
_scrub_store = json_store.get(_SCRUB_STORE_PATH, _scrub_default, version=1)


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _scrub_mutate(md: str, **fields):
    def _mutate(data: dict):
        arrays = data.setdefault("arrays", {})
        entry = arrays.setdefault(md, {"last_scrub": None, "mismatch_count": 0, "status": "idle"})
        entry.update(fields)
    _scrub_store.update(_mutate)


def get_scrub_results() -> dict:
    """Return stored scrub results per array."""
    data = _scrub_store.load()
    return data.get("arrays", {})


def start_scrub(md: str) -> dict:
    """Start a read-only consistency check (scrub) for an array.

    Writes ``check`` to ``/sys/block/<md>/md/sync_action`` via the root helper.
    Updates store status to ``running`` and records start time.
    """
    md_path = normalize_md(md)
    _scrub_mutate(md, status="running", last_scrub_start=_now_iso())
    try:
        result = _run_helper({"action": "scrub", "md": md_path})
    except RaidHelperError:
        _scrub_mutate(md, status="error")
        raise
    # Helper returns current status; store it for quick UI lookup.
    if "mismatch_count" in result:
        _scrub_mutate(md, mismatch_count=int(result.get("mismatch_count", 0)), status="running")
    return result


def poll_scrub(md: str) -> dict:
    """Poll scrub progress and update stored mismatch count.

    Reads ``md/sync_action`` and ``md/mismatch_cnt`` via helper. When the
    action returns to ``idle`` the scrub is finished and the result is
    persisted, with a notification if mismatches were found.
    """
    md_path = normalize_md(md)
    try:
        status = _run_helper({"action": "scrub_status", "md": md_path})
    except RaidHelperError:
        _scrub_mutate(md, status="error")
        raise
    mismatch = int(status.get("mismatch_count", 0))
    action = status.get("sync_action", "idle")
    if action == "idle":
        # Scrub finished
        _scrub_mutate(
            md,
            status="idle",
            mismatch_count=mismatch,
            last_scrub=_now_iso(),
        )
        if mismatch > 0:
            from backend.services.notifications_service import emit_event
            emit_event(
                "warning",
                f"RAID {md} scrub found {mismatch} mismatches",
                f"Array {md_path} consistency check completed with {mismatch} mismatches/bad blocks.",
                source="storage",
                dedupe_key=f"raid-scrub-mismatch:{md}",
            )
            logger.warning("RAID scrub %s finished with %d mismatches", md_path, mismatch)
        else:
            logger.info("RAID scrub %s finished clean", md_path)
    else:
        # Still running
        _scrub_mutate(md, status="running", mismatch_count=mismatch)
    return {"md": md_path, "mismatch_count": mismatch, "sync_action": action, "status": status.get("status")}


def scrub_all_arrays() -> dict:
    """Run a monthly scrub for every active array.

    Called by the cron job. Returns a summary per array.
    """
    arrays = get_raid_status().get("arrays", [])
    summary = {}
    for arr in arrays:
        name = arr.get("name")
        if not name:
            continue
        try:
            start_scrub(name)
            # In a real deployment we would poll until finished; for the
            # monthly cron we start it and let a separate poller update results.
            summary[name] = {"started": True, "status": "running"}
        except Exception as exc:
            logger.error("Failed to start scrub for %s: %s", name, exc, exc_info=True)
            summary[name] = {"started": False, "error": str(exc)}
    return summary
