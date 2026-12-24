"""EthOS NAS — application-layer sign-in guard (Secure SignIn, #453).

Persistent brute-force protection in front of ``POST /api/auth/login``: counts
failed password attempts per source IP inside a sliding window and temporarily
blocks the address with an escalating (exponential) lockout — the DSM "Auto
Block" idea at the application layer. The UFW autoban service stays the second,
firewall-level layer; this guard stops an online guesser at the door and
survives restarts (state in ``<DATA_DIR>/login_guard.json`` via json_store).

Safety invariants
-----------------
* Allowlisted IPs/CIDRs are never blocked and their failures are not counted —
  they also bypass the in-memory S1 throttle (trusted addresses, like DSM).
* Blocks are per single IP, time-limited and escalate on repeat offences:
  ``BASE_BLOCK_MINUTES × 2^(strikes-1)`` capped at ``MAX_BLOCK_MINUTES``.
* Every block and every unblock (manual or observed expiry) lands in the audit
  log with the IP and the reason (``login_blocked`` / ``login_unblocked``).
* Bounded state: failure lists are capped per IP, expired blocks are pruned on
  every write, allowlist has a hard entry cap.
"""

import ipaddress
import logging
import threading
import time
from typing import Any, Optional

from backend.config import settings
from backend.services import audit_service, json_store

logger = logging.getLogger("ethos-nas.services.login_guard")

_STORE = json_store.get(settings.DATA_DIR / "login_guard.json", dict, version=1)

# Aligned with the S1 in-memory throttle (_LOGIN_MAX_PER_IP = 10) so the two
# layers agree on when an address is abusive; this layer adds persistence,
# a longer window and escalating lockouts on top.
DEFAULT_MAX_ATTEMPTS = 10
MIN_MAX_ATTEMPTS = 3
MAX_MAX_ATTEMPTS = 50
DEFAULT_WINDOW_SECONDS = 900  # 15 min sliding window
MIN_WINDOW_SECONDS = 60
MAX_WINDOW_SECONDS = 86_400
BASE_BLOCK_MINUTES = 15  # first block; escalates ×2 per repeat offence
MAX_BLOCK_MINUTES = 1440  # cap at 24 h
MAX_ALLOWLIST = 200
MAX_FAILURES_PER_IP = 64  # bounded list — keep the newest entries only
MAX_TRACKED_BLOCKS = 500

_DEFAULT_CONFIG = {
    "enabled": True,
    "max_attempts": DEFAULT_MAX_ATTEMPTS,
    "window_seconds": DEFAULT_WINDOW_SECONDS,
    "allowlist": [],
}

_LOCK = threading.Lock()


def _default() -> dict:
    return {
        "config": dict(_DEFAULT_CONFIG, allowlist=[]),
        "failures": {},  # ip -> [[epoch, username], ...]
        "blocks": {},  # ip -> {"until": epoch, "strikes": int, "reason": str}
        "offenders": {},  # ip -> strikes (persists past expiry so blocks escalate)
    }


def _load() -> dict:
    data = _STORE.load()
    if not isinstance(data, dict):
        return _default()
    base = _default()
    cfg = data.get("config")
    base["config"] = {**_DEFAULT_CONFIG, "allowlist": [], **(cfg if isinstance(cfg, dict) else {})}
    for key in ("failures", "blocks", "offenders"):
        value = data.get(key)
        base[key] = value if isinstance(value, dict) else {}
    return base


def _config(data: dict) -> dict:
    cfg = data.get("config") or {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "max_attempts": int(cfg.get("max_attempts", DEFAULT_MAX_ATTEMPTS)),
        "window_seconds": int(cfg.get("window_seconds", DEFAULT_WINDOW_SECONDS)),
        "allowlist": [str(x) for x in (cfg.get("allowlist") or [])],
    }


def _matches_allowlist(ip: str, allowlist: list[str]) -> bool:
    if not ip or ip == "unknown":
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowlist:
        try:
            network = ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError:
            continue
        if addr in network:
            return True
    return False


def is_allowlisted(ip: str) -> bool:
    """True when the address (or its CIDR) is on the trusted allowlist."""
    with _LOCK:
        return _matches_allowlist(ip, _config(_load())["allowlist"])


def _prune_failures(failures: dict, ip: str, now: float, window: int) -> list:
    """Drop entries outside the sliding window; cap the list length."""
    recent = [entry for entry in failures.get(ip, []) if now - float(entry[0]) < window]
    if len(recent) > MAX_FAILURES_PER_IP:
        recent = recent[-MAX_FAILURES_PER_IP:]
    return recent


def _block_minutes(strikes: int) -> int:
    minutes = BASE_BLOCK_MINUTES * (2 ** max(0, strikes - 1))
    return min(minutes, MAX_BLOCK_MINUTES)


def check(ip: str) -> Optional[dict]:
    """Return the active block for ``ip`` (or None).

    Also observes lazy expiry: a block whose window has passed is removed and
    recorded as ``login_unblocked`` (reason: expired) so the audit trail shows
    every unblock, not only manual ones.
    """
    now = time.time()
    with _LOCK:
        data = _load()
        cfg = _config(data)
        block = (data.get("blocks") or {}).get(ip)
        if not block:
            return None
        try:
            until = float(block.get("until", 0))
        except (TypeError, ValueError):
            until = 0.0
        if until <= now:
            data["blocks"].pop(ip, None)
            _STORE.save(data)
            audit_service.record(
                "login_unblocked",
                target="session",
                detail=f"lockout expired ({block.get('reason', 'temporary block')})",
                ip=ip,
            )
            logger.info("Login guard: lockout for %s expired", ip)
            return None
        return {
            "ip": ip,
            "until": until,
            "remaining_seconds": max(0, int(until - now)),
            "strikes": int(block.get("strikes", 1)),
            "reason": block.get("reason", "temporary block"),
        }


def record_failure(ip: str, username: str = "") -> Optional[dict]:
    """Count one failed password attempt; block the IP when saturated.

    Returns the freshly created block dict when this failure triggered a block,
    otherwise None. Allowlisted addresses and disabled guards are ignored.
    """
    now = time.time()
    with _LOCK:
        data = _load()
        cfg = _config(data)
        if not cfg["enabled"] or _matches_allowlist(ip, cfg["allowlist"]) or not ip or ip == "unknown":
            return None
        failures = data.setdefault("failures", {})
        entries = _prune_failures(failures, ip, now, cfg["window_seconds"])
        entries.append([now, str(username)[:64]])
        failures[ip] = entries
        if len(entries) < cfg["max_attempts"]:
            _STORE.save(data)
            return None
        offenders = data.setdefault("offenders", {})
        strikes = int(offenders.get(ip, 0)) + 1
        offenders[ip] = strikes
        minutes = _block_minutes(strikes)
        until = now + minutes * 60
        reason = (
            f"{len(entries)} failed sign-in attempts from this IP within "
            f"{cfg['window_seconds'] // 60} min — blocked for {minutes} min"
        )
        data["blocks"][ip] = {"until": until, "strikes": strikes, "reason": reason}
        failures.pop(ip, None)
        # Bound the blocks map: drop the oldest expired/oldest-until entries.
        if len(data["blocks"]) > MAX_TRACKED_BLOCKS:
            for stale in sorted(data["blocks"], key=lambda k: data["blocks"][k].get("until", 0))[
                : len(data["blocks"]) - MAX_TRACKED_BLOCKS
            ]:
                data["blocks"].pop(stale, None)
        _STORE.save(data)
        audit_service.record(
            "login_blocked",
            target="session",
            detail=reason + (f" (last user: {username})" if username else ""),
            ip=ip,
        )
        logger.warning("Login guard: blocked %s — %s", ip, reason)
        return {"ip": ip, "until": until, "remaining_seconds": minutes * 60, "strikes": strikes, "reason": reason}


def record_success(ip: str, username: str = "") -> None:
    """A full successful login clears the IP's failures and any active block."""
    with _LOCK:
        data = _load()
        changed = False
        if data.get("failures", {}).pop(ip, None) is not None:
            changed = True
        if data.get("blocks", {}).pop(ip, None) is not None:
            changed = True
        if changed:
            _STORE.save(data)


def unblock(ip: str, actor: str = "") -> bool:
    """Manually lift a block (Settings → Secure SignIn). Returns True when one existed."""
    with _LOCK:
        data = _load()
        existed = data.get("blocks", {}).pop(ip, None) is not None
        data.get("failures", {}).pop(ip, None)
        if existed:
            _STORE.save(data)
            audit_service.record(
                "login_unblocked",
                target="session",
                detail=f"manual unblock{f' by {actor}' if actor else ''}",
                ip=ip,
            )
            logger.info("Login guard: manually unblocked %s", ip)
        return existed


def status() -> dict:
    """Full state for the Settings UI (config + active blocks)."""
    now = time.time()
    with _LOCK:
        data = _load()
        cfg = _config(data)
        blocks = []
        for ip, block in sorted((data.get("blocks") or {}).items(), key=lambda kv: kv[1].get("until", 0)):
            until = float(block.get("until", 0))
            if until <= now:
                continue
            blocks.append(
                {
                    "ip": ip,
                    "until": until,
                    "remaining_seconds": int(until - now),
                    "strikes": int(block.get("strikes", 1)),
                    "reason": block.get("reason", ""),
                }
            )
        return {"config": cfg, "blocks": blocks}


def update_config(
    *,
    enabled: Optional[bool] = None,
    max_attempts: Optional[int] = None,
    window_seconds: Optional[int] = None,
    allowlist: Optional[list[str]] = None,
) -> dict:
    """Validate and persist guard settings; returns the new config."""
    with _LOCK:
        data = _load()
        cfg = data.setdefault("config", {})
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if max_attempts is not None:
            attempts = int(max_attempts)
            if not MIN_MAX_ATTEMPTS <= attempts <= MAX_MAX_ATTEMPTS:
                raise ValueError(f"max_attempts must be between {MIN_MAX_ATTEMPTS} and {MAX_MAX_ATTEMPTS}")
            cfg["max_attempts"] = attempts
        if window_seconds is not None:
            window = int(window_seconds)
            if not MIN_WINDOW_SECONDS <= window <= MAX_WINDOW_SECONDS:
                raise ValueError(f"window_seconds must be between {MIN_WINDOW_SECONDS} and {MAX_WINDOW_SECONDS}")
            cfg["window_seconds"] = window
        if allowlist is not None:
            cleaned: list[str] = []
            for entry in allowlist:
                text = str(entry).strip()
                if not text:
                    continue
                try:
                    ipaddress.ip_network(text, strict=False)
                except ValueError as exc:
                    raise ValueError(f"invalid allowlist entry: {entry!r}") from exc
                if text not in cleaned:
                    cleaned.append(text)
            if len(cleaned) > MAX_ALLOWLIST:
                raise ValueError(f"allowlist is limited to {MAX_ALLOWLIST} entries")
            cfg["allowlist"] = cleaned
        _STORE.save(data)
        return _config(data)
