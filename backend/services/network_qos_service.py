"""Network QoS (egress shaping) service.

Manages per-interface egress limits via the root helper deploy/ethos-network
using tc/HTB. State is persisted in <DATA_DIR>/network_qos.json and re-applied
on service start.
"""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.network_qos_service")

STORE_NAME = "network_qos.json"
_HELPER_TIMEOUT = 15


class QoSServiceError(RuntimeError):
    pass


class QoSValidationError(QoSServiceError):
    pass


class QoSUnavailable(QoSServiceError):
    pass


def _helper_command() -> list[str]:
    if settings.NETWORK_VIA_SUDO:
        return ["sudo", "-n", settings.NETWORK_HELPER]
    return [settings.NETWORK_HELPER]


def _call_helper(request: dict) -> dict:
    try:
        result = subprocess.run(
            _helper_command(),
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise QoSUnavailable("Network helper timed out")
    except FileNotFoundError:
        raise QoSUnavailable("Network helper not found")
    except OSError as exc:
        raise QoSUnavailable(f"Network helper error: {exc}")

    if result.returncode != 0:
        # Helper returns JSON with ok:false
        try:
            resp = json.loads(result.stdout or "{}")
        except Exception:
            resp = {}
        if not resp.get("ok"):
            code = resp.get("error_code", "error")
            detail = resp.get("detail", "Helper error")
            if code == "invalid_input":
                raise QoSValidationError(detail)
            if code == "unavailable":
                raise QoSUnavailable(detail)
            raise QoSServiceError(detail)
        # Fallback
        raise QoSServiceError("Helper failed")

    try:
        resp = json.loads(result.stdout or "{}")
    except Exception:
        raise QoSServiceError("Invalid helper response")

    if not resp.get("ok"):
        code = resp.get("error_code", "error")
        detail = resp.get("detail", "Helper error")
        if code == "invalid_input":
            raise QoSValidationError(detail)
        if code == "unavailable":
            raise QoSUnavailable(detail)
        raise QoSServiceError(detail)

    return resp


def _store():
    return json_store.get(
        settings.DATA_DIR / STORE_NAME,
        lambda: {},
        version=1,
    )


def load_limits() -> dict[str, int]:
    try:
        data = _store().load()
    except Exception:
        logger.warning("network_qos store unreadable", exc_info=True)
        data = {}
    if not isinstance(data, dict):
        return {}
    # Ensure ints
    out = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, int):
            out[k] = v
    return out


def save_limits(limits: dict[str, int]) -> None:
    _store().save(limits)


def reapply_all() -> None:
    """Re-apply stored limits on service start."""
    limits = load_limits()
    for iface, rate in list(limits.items()):
        try:
            _call_helper({"action": "qos_set", "interface": iface, "rate": rate})
            logger.info("network_qos reapplied %s -> %s Mbit", iface, rate)
        except QoSValidationError as exc:
            logger.warning("network_qos reapply invalid for %s: %s", iface, exc)
            # Remove invalid entry
            limits.pop(iface, None)
        except QoSUnavailable:
            logger.warning("network_qos helper unavailable, skipping reapply")
            break
        except Exception as exc:
            logger.error("network_qos reapply failed for %s", iface, exc_info=True)
    # Persist cleaned limits
    save_limits(limits)


def get_limit(iface: str) -> dict[str, Any] | None:
    try:
        resp = _call_helper({"action": "qos_list", "interface": iface})
    except QoSUnavailable:
        raise
    except QoSValidationError as exc:
        raise QoSValidationError(str(exc))
    limit = resp.get("limit")
    if not limit:
        return None
    return {"interface": iface, "rate_mbit": limit.get("rate_mbit")}


def list_limits() -> list[dict[str, Any]]:
    """Return stored limits with current tc state."""
    limits = load_limits()
    out = []
    for iface, rate in limits.items():
        try:
            resp = _call_helper({"action": "qos_list", "interface": iface})
            active_rate = resp.get("limit", {}).get("rate_mbit")
        except Exception:
            active_rate = None
        out.append(
            {
                "interface": iface,
                "rate_mbit": rate,
                "active_rate_mbit": active_rate,
                "active": active_rate is not None,
            }
        )
    return out


def set_limit(iface: str, rate: int) -> dict[str, Any]:
    if not isinstance(rate, int) or rate < 1 or rate > 10000:
        raise QoSValidationError("Rate must be integer between 1 and 10000 Mbit")
    # Call helper
    resp = _call_helper({"action": "qos_set", "interface": iface, "rate": rate})
    limits = load_limits()
    limits[iface] = rate
    save_limits(limits)
    return {"interface": iface, "rate_mbit": rate, "ok": True}


def delete_limit(iface: str) -> dict[str, Any]:
    # Call helper with rate None to remove
    resp = _call_helper({"action": "qos_set", "interface": iface, "rate": None})
    limits = load_limits()
    limits.pop(iface, None)
    save_limits(limits)
    return {"interface": iface, "removed": True}
