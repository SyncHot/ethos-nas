"""EthOS NAS — power schedule / Wake-on-LAN entries (#180).

Persisted power entries (currently only ``type="wol"``) behind a versioned
json_store, plus the "send now" magic-packet action. The schedule *execution*
engine is deliberately out of scope (ticket #180): entries may carry an
optional ``HH:MM`` time that a future trigger can pick up, but nothing fires
on it yet.

Rules:
- Store is versioned (``version=1``) with a migrate callable; bounded at
  ``MAX_ENTRIES`` — creation beyond the cap is rejected, never silently
  dropped (AGENTS.md Stores: no unbounded lists).
- WoL send uses a plain Python UDP socket (argument-free, no subprocess,
  no shell) and never raises: failures come back as ``(False, detail)`` and
  are reported through the notification center via ``emit_event``.
- Never log MAC-adjacent secrets — there are none here, but keep request
  bodies out of logs (AGENTS.md Logging).
"""

import ipaddress
import logging
import re
import socket
import uuid
import asyncio
from datetime import datetime, timezone, date

from backend.config import settings
from backend.services import json_store
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.power_schedule_service")

DATA_FILE = settings.DATA_DIR / "power_schedule.json"
SCHEMA_VERSION = 2

# Hard cap — the list is admin-managed and small by nature; a runaway client
# must not grow the store without bound.
MAX_ENTRIES = 100

WOL_PORT = 9
BROADCAST_ADDR = "255.255.255.255"

_MAC_RE = re.compile(r"^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "entries": []}


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("power schedule store is not an object with an entries list")
    if from_version < 2:
        for e in data.get("entries", []):
            if isinstance(e, dict):
                e.setdefault("weekly_plan", [])
                e.setdefault("exceptions", [])
                # Keep legacy single schedule as a fallback if weekly_plan empty
                if e.get("schedule") and not e.get("weekly_plan"):
                    # Convert legacy single schedule to weekly plan with empty day? Skip for now.
                    pass
    data["entries"] = [e for e in data["entries"] if isinstance(e, dict) and e.get("id")]
    return data


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=_migrate)


# ── Validation / normalisation ───────────────────────────────────────────────


def normalize_mac(raw: str) -> str:
    """Return the MAC in lowercase colon form, or raise ``ValueError``."""
    text = str(raw or "").strip()
    if not _MAC_RE.match(text):
        raise ValueError("MAC address must look like AA:BB:CC:DD:EE:FF")
    return ":".join(part.lower() for part in re.split("[:-]", text))


def validate_ip(raw: str) -> str:
    """Return a valid IPv4/IPv6 address string, or raise ``ValueError``."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        raise ValueError("IP address is not valid") from None


def validate_schedule(raw: str) -> str:
    """Return an ``HH:MM`` (24 h) string or empty, or raise ``ValueError``."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if not _TIME_RE.match(text):
        raise ValueError("Schedule time must be HH:MM (24-hour)")
    return text


def validate_weekly_plan(raw) -> list[dict]:
    """Validate weekly_plan list of {day:0-6, time:'HH:MM'}."""
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("weekly_plan must be a list")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("weekly_plan items must be objects")
        day = item.get("day")
        time_str = item.get("time")
        if day is None or time_str is None:
            raise ValueError("weekly_plan item requires day and time")
        try:
            day_int = int(day)
        except Exception:
            raise ValueError("weekly_plan day must be integer 0-6")
        if not 0 <= day_int <= 6:
            raise ValueError("weekly_plan day must be between 0 and 6")
        if not _TIME_RE.match(str(time_str)):
            raise ValueError("weekly_plan time must be HH:MM")
        out.append({"day": day_int, "time": str(time_str)})
    return out


def validate_exceptions(raw) -> list[str]:
    """Validate exceptions as list of ISO date strings YYYY-MM-DD."""
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("exceptions must be a list")
    out = []
    for d in raw:
        if not isinstance(d, str):
            raise ValueError("exception date must be a string")
        try:
            # Validate format
            datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("exception date must be YYYY-MM-DD")
        out.append(d)
    return out


# ── Magic packet ─────────────────────────────────────────────────────────────


def magic_packet(mac: str) -> bytes:
    """Build the Wake-on-LAN magic packet for a MAC address.

    ``FF`` × 6 followed by the MAC bytes repeated 16 times — the standard
    payload every WoL-capable NIC listens for. Raises ``ValueError`` on a
    malformed MAC.
    """
    mac_bytes = bytes.fromhex(normalize_mac(mac).replace(":", ""))
    if len(mac_bytes) != 6:
        raise ValueError("MAC address must be 6 bytes")
    return b"\xff" * 6 + mac_bytes * 16


def send_wol(entry: dict) -> tuple[bool, str]:
    """Attempt to wake the entry's target. Never raises.

    Sends the magic packet as UDP broadcast; when the entry carries an IP,
    also sends it to that address (directed/unicast fallback for routers
    that do not forward broadcasts). Returns ``(ok, detail)`` — UDP is
    connectionless, so ``ok`` means "the packet left this host", not "the
    target woke up".
    """
    mac = str(entry.get("mac") or "")
    ip = str(entry.get("ip") or "")
    name = str(entry.get("name") or mac)
    try:
        packet = magic_packet(mac)
    except ValueError as exc:
        logger.error("WoL entry %s has an invalid MAC: %s", entry.get("id"), exc)
        return False, f"Invalid MAC address for '{name}': {exc}"

    targets = [BROADCAST_ADDR]
    if ip:
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            logger.error("WoL entry %s has an invalid IP: %s", entry.get("id"), ip)
            return False, f"Invalid IP address for '{name}': {ip}"
        targets.append(ip)

    sent = []
    errors = []
    sock = None
    try:
        family = socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2.0)
        for target in targets:
            try:
                sock.sendto(packet, (target, WOL_PORT))
                sent.append(target)
            except OSError as exc:
                errors.append(f"{target}: {exc}")
    except OSError as exc:
        logger.error("WoL send failed for entry %s", entry.get("id"), exc_info=True)
        return False, f"Could not send the magic packet for '{name}': {exc}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                # Closing a failed socket can itself fail; nothing left to do.
                pass

    if not sent:
        detail = f"Magic packet send failed for '{name}'" + (f": {'; '.join(errors)}" if errors else "")
        logger.error(detail)
        return False, detail

    detail = f"Magic packet sent for '{name}' to {', '.join(sent)} (UDP — delivery not confirmed)"
    logger.info("WoL %s", detail)
    return True, detail


# ── CRUD ─────────────────────────────────────────────────────────────────────


def _clean_entry(raw: dict) -> dict:
    return {
        "id": str(raw.get("id") or "")[:32],
        "name": str(raw.get("name") or "")[:64],
        "type": "wol",
        "mac": normalize_mac(raw.get("mac") or ""),
        "ip": validate_ip(raw.get("ip") or ""),
        "schedule": validate_schedule(raw.get("schedule") or ""),
        "weekly_plan": validate_weekly_plan(raw.get("weekly_plan")),
        "exceptions": validate_exceptions(raw.get("exceptions")),
        "enabled": bool(raw.get("enabled", True)),
        "created_at": str(raw.get("created_at") or _now_iso()),
        "updated_at": _now_iso(),
        "last_sent_at": str(raw.get("last_sent_at") or ""),
        "last_result": str(raw.get("last_result") or ""),
    }


def list_entries() -> list[dict]:
    """All power entries, oldest first."""
    data = _STORE.load()
    return [e for e in data.get("entries", []) if isinstance(e, dict)]


def get_entry(entry_id: str) -> dict | None:
    for entry in list_entries():
        if entry.get("id") == entry_id:
            return entry
    return None


def create_entry(payload: dict) -> dict:
    """Validate and persist a new entry. Raises ``ValueError`` on bad input."""
    entry = _clean_entry({**payload, "id": uuid.uuid4().hex[:12]})

    def _mutate(store: dict) -> dict:
        entries = store.setdefault("entries", [])
        if len(entries) >= MAX_ENTRIES:
            raise ValueError(f"Power entry cap reached ({MAX_ENTRIES})")
        entries.append(entry)
        return entry

    try:
        return _STORE.update(_mutate)
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 — surface a real error, never a fake save
        logger.error("Could not persist power entry", exc_info=True)
        raise ValueError("Could not save the power entry") from None


def update_entry(entry_id: str, payload: dict) -> dict | None:
    """Merge ``payload`` into an existing entry. Raises ``ValueError`` on bad input."""
    updated: dict | None = None

    def _mutate(store: dict) -> None:
        nonlocal updated
        for index, entry in enumerate(store.get("entries", [])):
            if not isinstance(entry, dict) or entry.get("id") != entry_id:
                continue
            merged = {
                **entry,
                **{
                    k: v
                    for k, v in payload.items()
                    if k in ("name", "mac", "ip", "schedule", "weekly_plan", "exceptions", "enabled")
                },
            }
            cleaned = _clean_entry(merged)
            cleaned["id"] = entry_id
            cleaned["created_at"] = entry.get("created_at") or cleaned["created_at"]
            cleaned["last_sent_at"] = entry.get("last_sent_at") or ""
            cleaned["last_result"] = entry.get("last_result") or ""
            store["entries"][index] = cleaned
            updated = cleaned
            return
        raise ValueError(f"Unknown power entry: {entry_id}")

    try:
        _STORE.update(_mutate)
    except ValueError:
        raise
    except Exception:  # noqa: BLE001
        logger.error("Could not update power entry %s", entry_id, exc_info=True)
        raise ValueError("Could not save the power entry") from None
    return updated


def delete_entry(entry_id: str) -> bool:
    removed = False

    def _mutate(store: dict) -> bool:
        nonlocal removed
        entries = store.get("entries", [])
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("id") == entry_id)]
        removed = len(kept) != len(entries)
        store["entries"] = kept
        return removed

    try:
        _STORE.update(_mutate)
    except Exception:  # noqa: BLE001
        logger.error("Could not delete power entry %s", entry_id, exc_info=True)
        return False
    if removed:
        logger.info("Deleted power entry %s", entry_id)
    return removed


def record_send_result(entry_id: str, ok: bool, detail: str) -> None:
    """Stamp ``last_sent_at`` / ``last_result`` and notify through the center."""

    def _mutate(store: dict) -> None:
        for entry in store.get("entries", []):
            if isinstance(entry, dict) and entry.get("id") == entry_id:
                entry["last_sent_at"] = _now_iso()
                entry["last_result"] = detail[:512]
                return

    try:
        _STORE.update(_mutate)
    except Exception:  # noqa: BLE001 — the notification matters more than the stamp
        logger.error("Could not record WoL result for %s", entry_id, exc_info=True)

    emit_event(
        "success" if ok else "error",
        "Wake-on-LAN sent" if ok else "Wake-on-LAN failed",
        detail,
        source="power",
        dedupe_key=f"wol:{entry_id}",
    )


def send_now(entry_id: str) -> tuple[bool, str] | None:
    """Send the magic packet for an entry and record + notify the outcome.

    Returns ``(ok, detail)``, or ``None`` when the entry does not exist.
    """
    entry = get_entry(entry_id)
    if entry is None:
        return None
    ok, detail = send_wol(entry)
    record_send_result(entry_id, ok, detail)
    return ok, detail


# ── Calendar scheduler ────────────────────────────────────────────────────────

_CHECK_INTERVAL_SECONDS = 60.0
_calendar_task = None
_last_checked_day = None


def _parse_time(t: str) -> tuple[int, int]:
    h, m = t.split(":")
    return int(h), int(m)


def _now_dt(forced: datetime | None = None) -> datetime:
    return forced or datetime.now(timezone.utc)


def _is_exception_date(entry: dict, dt: datetime) -> bool:
    iso = dt.date().isoformat()
    return iso in entry.get("exceptions", [])


def _matches_weekly_plan(entry: dict, dt: datetime) -> bool:
    """Return True if dt matches one of the entry's weekly_plan times."""
    plan = entry.get("weekly_plan", [])
    if not plan:
        return False
    weekday = dt.weekday()  # Monday=0
    target_time = dt.strftime("%H:%M")
    for item in plan:
        if item.get("day") == weekday and item.get("time") == target_time:
            return True
    return False


def evaluate_calendar(entry: dict, now: datetime | None = None) -> dict:
    """Pure evaluation: does entry need to fire now?"""
    dt = _now_dt(now)
    result = {
        "should_fire": False,
        "reason": "no match",
        "exception": False,
    }
    if not entry.get("enabled"):
        result["reason"] = "disabled"
        return result
    if _is_exception_date(entry, dt):
        result["exception"] = True
        result["reason"] = "exception date"
        return result
    if _matches_weekly_plan(entry, dt):
        result["should_fire"] = True
        result["reason"] = "weekly plan match"
        return result
    # Fallback to legacy single schedule
    schedule = entry.get("schedule")
    if schedule:
        if dt.strftime("%H:%M") == schedule:
            result["should_fire"] = True
            result["reason"] = "legacy schedule match"
            return result
    return result


async def _calendar_tick() -> None:
    global _last_checked_day
    now = _now_dt()
    # Avoid re-checking same minute too often
    day_key = now.strftime("%Y-%m-%d %H:%M")
    if _last_checked_day == day_key:
        return
    _last_checked_day = day_key

    entries = list_entries()
    for entry in entries:
        if not entry.get("enabled"):
            continue
        ev = evaluate_calendar(entry, now)
        if ev["should_fire"]:
            # Fire WoL
            ok, detail = send_wol(entry)
            record_send_result(str(entry.get("id") or ""), ok, detail)
            # Audit log
            logger.info("Power calendar fired entry %s at %s — %s", entry.get("id"), now.isoformat(), detail)
            # Emit notification
            emit_event(
                "success" if ok else "error",
                "Power calendar wake",
                f"Entry '{entry.get('name')}' triggered by calendar: {detail}",
                source="power-calendar",
                dedupe_key=f"power-calendar:{entry.get('id')}:{now.strftime('%Y-%m-%d %H:%M')}",
            )
        elif ev["exception"]:
            logger.debug(
                "Power calendar skipped entry %s due to exception date %s", entry.get("id"), now.date().isoformat()
            )


async def _calendar_loop() -> None:
    while True:
        try:
            await _calendar_tick()
        except Exception as exc:  # noqa: BLE001
            logger.error("Power calendar tick failed", exc_info=True)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)


def start_calendar_checker() -> None:
    global _calendar_task
    if _calendar_task is not None and not _calendar_task.done():
        return
    logger.info("Power calendar checker starting (interval=%.0fs)", _CHECK_INTERVAL_SECONDS)
    _calendar_task = asyncio.create_task(_calendar_loop())


async def stop_calendar_checker() -> None:
    global _calendar_task
    if _calendar_task is not None:
        _calendar_task.cancel()
        try:
            await _calendar_task
        except asyncio.CancelledError:
            # harmless: task was cancelled intentionally
            pass
        _calendar_task = None
