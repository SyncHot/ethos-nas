"""LAN / Wi-Fi selection via NetworkManager (EthOS Network app).

The backend runs as the unprivileged ``ethos-nas`` user, so every privileged
NetworkManager operation goes through the root-owned helper
``deploy/ethos-network`` (argument-free sudo rule, JSON request on stdin).
This module validates requests, serialises mutations, keeps the user's
preferred-uplink state in ``<DATA_DIR>/network_prefs.json`` and never logs or
returns Wi-Fi passwords.

Behaviour on hosts without NetworkManager (the EthOS OS image uses
systemd-networkd): read endpoints report ``available: false`` with a clear
reason and mutating actions return 503 — the existing read-only Network
endpoints keep working.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.network_manager_service")

SSID_MAX_BYTES = 32
WPA_PASSWORD_MIN = 8
WPA_PASSWORD_MAX = 63
WPA_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
VALID_SECURITY = frozenset({"open", "wpa-psk", "sae"})
MAX_NETWORKS = 40

_HELPER_STATUS_TIMEOUT = 15
_SCAN_CACHE_LOCK = threading.Lock()
_SCAN_CACHE: dict = {"at": 0.0, "scanned_at": None, "networks": None, "wifi_present": False}
_CONNECTIVITY_CACHE_LOCK = threading.Lock()
_CONNECTIVITY_CACHE: dict = {"at": 0.0, "data": None}
_MUTATION_LOCK = threading.Lock()
_PREFS_STORE = None

PREFERENCES_STORE_NAME = "network_prefs.json"


class NetworkError(RuntimeError):
    """Base class for LAN/Wi-Fi failures mapped to HTTP responses."""


class NetworkValidationError(NetworkError):
    """Invalid input or failed Wi-Fi authentication (HTTP 400)."""


class NetworkConflict(NetworkError):
    """State conflict: busy, no LAN, no saved profile or no adapter (HTTP 409)."""


class NetworkUnavailable(NetworkError):
    """Helper or NetworkManager unavailable (HTTP 503 / available:false)."""


class NetworkBadGateway(NetworkError):
    """NetworkManager/helper failed to perform the operation (HTTP 502)."""


class NetworkTimeout(NetworkError):
    """Helper timed out (HTTP 504)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def reset_state() -> None:
    """Reset cached preferences/cache (tests change DATA_DIR between cases)."""
    global _PREFS_STORE
    _PREFS_STORE = None
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE.update({"at": 0.0, "scanned_at": None, "networks": None, "wifi_present": False})
    with _CONNECTIVITY_CACHE_LOCK:
        _CONNECTIVITY_CACHE.update({"at": 0.0, "data": None})


def _invalidate_connectivity_cache() -> None:
    with _CONNECTIVITY_CACHE_LOCK:
        _CONNECTIVITY_CACHE.update({"at": 0.0, "data": None})


def _helper_command() -> list[str]:
    if settings.NETWORK_VIA_SUDO:
        return ["sudo", "-n", settings.NETWORK_HELPER]
    return [settings.NETWORK_HELPER]


def _prefs_store():
    global _PREFS_STORE
    if _PREFS_STORE is None:
        _PREFS_STORE = json_store.get(
            settings.DATA_DIR / PREFERENCES_STORE_NAME,
            lambda: {"preferred": "lan", "last_ssid": None},
            version=1,
        )
    return _PREFS_STORE


def get_preferences() -> dict:
    """Return ``{preferred: 'lan'|'wifi', last_ssid: str|None}`` safely."""
    try:
        state = _prefs_store().load()
    except Exception:  # noqa: BLE001 — a broken store must not break connectivity
        logger.warning("network: preferences store unreadable", exc_info=True)
        state = {}
    if not isinstance(state, dict):
        state = {}
    preferred = state.get("preferred")
    if preferred not in ("lan", "wifi"):
        preferred = "lan"
    last_ssid = state.get("last_ssid")
    if not isinstance(last_ssid, str) or not last_ssid:
        last_ssid = None
    return {"preferred": preferred, "last_ssid": last_ssid}


def _save_preferences(preferred: str, last_ssid: str | None) -> None:
    if preferred not in ("lan", "wifi"):
        preferred = "lan"
    if not isinstance(last_ssid, str) or not last_ssid:
        last_ssid = None
    _prefs_store().save({"preferred": preferred, "last_ssid": last_ssid})


def _map_helper_error(code: str, detail: str) -> NetworkError:
    detail = str(detail or "Network operation failed").strip() or "Network operation failed"
    if code in ("invalid_input", "auth_failed"):
        return NetworkValidationError(detail)
    if code == "unavailable":
        return NetworkUnavailable(detail)
    if code == "timeout":
        return NetworkTimeout(detail)
    if code in ("busy", "lan_unavailable", "not_saved", "no_wifi", "not_connected"):
        return NetworkConflict(detail)
    if code in ("nm_error", "connect_failed"):
        return NetworkBadGateway(detail)
    return NetworkBadGateway("Network operation failed")


def _call_helper(request: dict, *, timeout: int | None = None) -> dict:
    """Run one helper request. Never logs the request (it may hold a password)."""
    action = str(request.get("action") or "unknown")
    budget = timeout if timeout is not None else settings.NETWORK_HELPER_TIMEOUT
    try:
        result = subprocess.run(
            _helper_command(),
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=budget,
        )
    except subprocess.TimeoutExpired:
        logger.error("Network helper timed out (action=%s)", action)
        raise NetworkTimeout("Network helper timed out") from None
    except FileNotFoundError:
        logger.error("Network helper is unavailable (action=%s)", action)
        raise NetworkUnavailable("Network helper is unavailable; rerun setup_service.sh once on this server") from None
    except OSError as exc:
        logger.error("Network helper could not run (action=%s): %s", action, exc.__class__.__name__)
        raise NetworkUnavailable("Network helper is unavailable; rerun setup_service.sh once on this server") from None

    response = None
    if (result.stdout or "").strip():
        try:
            response = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError):
            response = None
    if isinstance(response, dict) and response.get("ok") is False:
        code = str(response.get("error_code") or "error")
        detail = str(response.get("detail") or "Network operation failed")
        logger.error("Network helper refused/failed (action=%s, code=%s): %s", action, code, detail)
        raise _map_helper_error(code, detail)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip().splitlines()
        message = stderr[-1] if stderr else f"helper exited {result.returncode}"
        logger.error("Network helper failed (action=%s, exit=%s): %s", action, result.returncode, message)
        lowered = message.lower()
        if (
            "command not found" in lowered
            or "no such file" in lowered
            or ("password" in lowered and "required" in lowered)
            or "interactive authentication" in lowered
            or "must run as root" in lowered
        ):
            raise NetworkUnavailable("Network helper is unavailable; rerun setup_service.sh once on this server")
        raise NetworkBadGateway("Network operation failed")
    if not isinstance(response, dict) or response.get("ok") is not True:
        logger.error("Network helper returned invalid data (action=%s)", action)
        raise NetworkBadGateway("Network helper returned an invalid response")
    return response


def _notify(kind: str, title: str, message: str = "") -> None:
    """Best-effort Notification Center event; never breaks the request."""
    try:
        from backend.services.notifications_service import emit_event

        emit_event(kind, title, message, source="network")
    except Exception:  # noqa: BLE001
        logger.warning("network: could not emit notification %r", title, exc_info=True)


def _default_route_dev() -> str | None:
    """Default-route interface via ``ip -j route show default`` (never raises)."""
    try:
        result = subprocess.run(
            ["ip", "-j", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        routes = json.loads(result.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, TypeError, json.JSONDecodeError):
        return None
    for route in routes if isinstance(routes, list) else []:
        if isinstance(route, dict) and route.get("dev"):
            return str(route["dev"])
    return None


def _normalize_wired(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "present": bool(raw.get("present")),
        "connected": bool(raw.get("connected")),
        "interface": raw.get("interface") if isinstance(raw.get("interface"), str) else None,
        "ipv4": raw.get("ipv4") if isinstance(raw.get("ipv4"), str) else None,
        "connection": raw.get("connection") if isinstance(raw.get("connection"), str) else None,
    }


def _normalize_wifi(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    signal = raw.get("signal")
    try:
        signal = max(0, min(100, int(signal))) if signal is not None else None
    except (TypeError, ValueError):
        signal = None
    return {
        "present": bool(raw.get("present")),
        "connected": bool(raw.get("connected")),
        "interface": raw.get("interface") if isinstance(raw.get("interface"), str) else None,
        "ssid": raw.get("ssid") if isinstance(raw.get("ssid"), str) else None,
        "signal": signal,
        "ipv4": raw.get("ipv4") if isinstance(raw.get("ipv4"), str) else None,
        "connection": raw.get("connection") if isinstance(raw.get("connection"), str) else None,
    }


def _unavailable_connectivity(reason: str, prefs: dict) -> dict:
    return {
        "available": False,
        "backend": "unavailable",
        "reason": reason,
        "preferred": prefs["preferred"],
        "active_uplink": None,
        "wired": _normalize_wired({}),
        "wifi": _normalize_wifi({}),
        "last_ssid": prefs["last_ssid"],
    }


def _active_uplink(wired: dict, wifi: dict, route_dev: str | None, preferred: str) -> str | None:
    if route_dev:
        if wifi.get("interface") and route_dev == wifi["interface"]:
            return "wifi"
        if wired.get("interface") and route_dev == wired["interface"]:
            return "lan"
    if wifi.get("connected") and not wired.get("connected"):
        return "wifi"
    if wired.get("connected") and not wifi.get("connected"):
        return "lan"
    if wired.get("connected") and wifi.get("connected"):
        return "wifi" if preferred == "wifi" else "lan"
    return None


def get_connectivity() -> dict:
    """Current LAN/Wi-Fi state plus the stored preference."""
    now = time.monotonic()
    cache_seconds = settings.NETWORK_CONNECTIVITY_CACHE_SECONDS
    with _CONNECTIVITY_CACHE_LOCK:
        cached = _CONNECTIVITY_CACHE.get("data")
        cached_at = _as_float(_CONNECTIVITY_CACHE.get("at"), 0.0)
        if cached is not None and now - cached_at <= cache_seconds:
            # Return a deep copy to avoid external mutation
            return copy.deepcopy(cached)
    prefs = get_preferences()
    try:
        response = _call_helper({"action": "status"}, timeout=_HELPER_STATUS_TIMEOUT)
    except NetworkUnavailable as exc:
        result = _unavailable_connectivity(str(exc), prefs)
    else:
        if not response.get("available"):
            result = _unavailable_connectivity(
                str(response.get("reason") or "NetworkManager is not available on this host"), prefs
            )
        else:
            wired = _normalize_wired(response.get("wired"))
            wifi = _normalize_wifi(response.get("wifi"))
            route_dev = _default_route_dev()
            result = {
                "available": True,
                "backend": str(response.get("backend") or "networkmanager"),
                "reason": None,
                "preferred": prefs["preferred"],
                "active_uplink": _active_uplink(wired, wifi, route_dev, prefs["preferred"]),
                "wired": wired,
                "wifi": wifi,
                "last_ssid": prefs["last_ssid"],
            }
    with _CONNECTIVITY_CACHE_LOCK:
        _CONNECTIVITY_CACHE["at"] = now
        _CONNECTIVITY_CACHE["data"] = result
    return copy.deepcopy(result)


def _normalize_network(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    ssid = raw.get("ssid")
    if not isinstance(ssid, str) or not ssid or CONTROL_RE.search(ssid):
        return None
    try:
        signal = max(0, min(100, int(raw.get("signal", 0))))
    except (TypeError, ValueError):
        signal = 0
    security = raw.get("security")
    if security not in VALID_SECURITY:
        security = "unsupported"
    label = raw.get("security_label")
    if not isinstance(label, str) or not label:
        label = "Open" if security == "open" else "Unsupported"
    return {
        "ssid": ssid,
        "signal": signal,
        "security": security,
        "security_label": label,
        "connected": bool(raw.get("connected")),
        "saved": bool(raw.get("saved")),
    }


def scan_wifi(refresh: bool = False) -> dict:
    """Scan nearby Wi-Fi networks (10 s cache, max 40, no BSSIDs/passwords)."""
    now = time.monotonic()
    cache_seconds = settings.NETWORK_SCAN_CACHE_SECONDS
    with _SCAN_CACHE_LOCK:
        cached = (
            not refresh
            and _SCAN_CACHE.get("networks") is not None
            and now - _as_float(_SCAN_CACHE.get("at"), 0.0) <= cache_seconds
        )
        if cached:
            return {
                "available": True,
                "backend": "networkmanager",
                "reason": None,
                "networks": [dict(item) for item in _SCAN_CACHE["networks"]],
                "scanned_at": _SCAN_CACHE["scanned_at"],
                "cached": True,
                "wifi_present": bool(_SCAN_CACHE.get("wifi_present", True)),
            }
    try:
        response = _call_helper({"action": "scan_wifi"}, timeout=settings.NETWORK_HELPER_TIMEOUT)
    except NetworkUnavailable as exc:
        return {
            "available": False,
            "backend": "unavailable",
            "reason": str(exc),
            "networks": [],
            "scanned_at": _now_iso(),
            "cached": False,
            "wifi_present": False,
        }
    if not response.get("available", True):
        return {
            "available": False,
            "backend": "unavailable",
            "reason": str(response.get("reason") or "NetworkManager is not available"),
            "networks": [],
            "scanned_at": _now_iso(),
            "cached": False,
            "wifi_present": False,
        }
    networks = []
    seen = set()
    for raw in response.get("networks") or []:
        item = _normalize_network(raw)
        if item is None or item["ssid"] in seen:
            continue
        seen.add(item["ssid"])
        networks.append(item)
    networks.sort(key=lambda item: (0 if item["connected"] else 1, -item["signal"], item["ssid"].lower()))
    networks = networks[:MAX_NETWORKS]
    scanned_at = _now_iso()
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE.update(
            {
                "at": time.monotonic(),
                "scanned_at": scanned_at,
                "networks": [dict(item) for item in networks],
                "wifi_present": bool(response.get("wifi_present", True)),
            }
        )
    return {
        "available": True,
        "backend": "networkmanager",
        "reason": None,
        "networks": networks,
        "scanned_at": scanned_at,
        "cached": False,
        "wifi_present": bool(response.get("wifi_present", True)),
    }


def _validate_ssid(value) -> str:
    if not isinstance(value, str) or not value:
        raise NetworkValidationError("SSID must be a non-empty string")
    if len(value.encode("utf-8")) > SSID_MAX_BYTES:
        raise NetworkValidationError(f"SSID must be at most {SSID_MAX_BYTES} UTF-8 bytes")
    if CONTROL_RE.search(value):
        raise NetworkValidationError("SSID must not contain control characters")
    return value


def _validate_security(value) -> str:
    if not isinstance(value, str) or value not in VALID_SECURITY:
        raise NetworkValidationError("Unsupported Wi-Fi security type (use open, wpa-psk or sae)")
    return value


def _validate_password(value, security: str) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise NetworkValidationError("Password must be a string")
    if security == "open":
        if value:
            raise NetworkValidationError("Open networks require no password")
        return ""
    if value == "":
        # Allowed only when the helper can reuse an existing saved profile.
        return ""
    if len(value) < WPA_PASSWORD_MIN or len(value) > WPA_PASSWORD_MAX:
        if WPA_HEX_RE.fullmatch(value):
            return value
        raise NetworkValidationError(
            f"Wi-Fi password must be {WPA_PASSWORD_MIN}-{WPA_PASSWORD_MAX} characters or 64 hex digits"
        )
    if CONTROL_RE.search(value):
        raise NetworkValidationError("Wi-Fi password must not contain control characters")
    return value


@contextmanager
def _mutation_guard():
    if not _MUTATION_LOCK.acquire(blocking=False):
        raise NetworkConflict("Another network change is already in progress")
    try:
        yield
    finally:
        _MUTATION_LOCK.release()


def connect_wifi(ssid, password="", security="wpa-psk") -> dict:
    """Save/connect the selected Wi-Fi network and prefer it (LAN stays up)."""
    ssid = _validate_ssid(ssid)
    security = _validate_security(security)
    password = _validate_password(password, security)
    with _mutation_guard():
        _call_helper(
            {
                "action": "connect_wifi",
                "ssid": ssid,
                "security": security,
                "password": password,
            }
        )
        _save_preferences("wifi", ssid)
        logger.info("network: Wi-Fi connected ssid=%r (LAN kept as fallback)", ssid[:40])
        _notify(
            "success",
            "Wi-Fi connected",
            f"Connected to {ssid}. LAN remains connected as a fallback.",
        )
        _invalidate_connectivity_cache()
    return get_connectivity()


def set_preferred_uplink(mode, ssid=None) -> dict:
    """Switch preference to LAN (disconnect Wi-Fi) or back to a saved Wi-Fi."""
    if mode not in ("lan", "wifi"):
        raise NetworkValidationError("mode must be lan or wifi")
    if mode == "lan":
        if ssid not in (None, ""):
            raise NetworkValidationError("ssid is only valid for Wi-Fi mode")
        with _mutation_guard():
            _call_helper({"action": "prefer_uplink", "mode": "lan", "ssid": None})
            prefs = get_preferences()
            _save_preferences("lan", prefs["last_ssid"])
            logger.info("network: preferred uplink set to LAN")
            _notify("info", "Using LAN", "Wired LAN is now the preferred connection; Wi-Fi is disconnected.")
            _invalidate_connectivity_cache()
        return get_connectivity()

    prefs = get_preferences()
    target = ssid if ssid not in (None, "") else prefs["last_ssid"]
    if not target:
        raise NetworkConflict("No saved Wi-Fi network to use; connect to a Wi-Fi network first")
    target = _validate_ssid(target)
    with _mutation_guard():
        _call_helper({"action": "prefer_uplink", "mode": "wifi", "ssid": target})
        _save_preferences("wifi", target)
        logger.info("network: preferred uplink set to Wi-Fi ssid=%r", target[:40])
        _notify(
            "info",
            "Using Wi-Fi",
            f"Wi-Fi {target} is preferred; LAN remains connected as a fallback.",
        )
        _invalidate_connectivity_cache()
    return get_connectivity()
