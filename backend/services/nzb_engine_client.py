"""Loopback client for the ``ethos-nzb-engine`` package (#577).

The NZB engine fetches NNTP segments and decodes yEnc. Core never imports the
package; it talks HTTP to its loopback port via ``services/package_client.py``.
"""

import logging
from typing import Any

from backend.services import package_client

logger = logging.getLogger("ethos-nas.services.nzb_engine_client")

PKG_ID = "ethos-nzb-engine"

ENGINE_MISSING = 'Silnik NZB nie jest zainstalowany — zainstaluj pakiet "NZB Engine" w Packages.'

RESOLVE_TIMEOUT = 30
CALL_TIMEOUT = 120


class NzbEngineMissing(Exception):
    """Package not installed or not running."""


class NzbEngineError(Exception):
    """Engine answered with error or unusable payload."""


def is_installed() -> bool:
    return package_client.is_available(PKG_ID)


def _wrap(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except package_client.PackageUnavailable as exc:
        raise NzbEngineMissing(str(exc) or ENGINE_MISSING) from exc
    except package_client.PackageCallError as exc:
        raise NzbEngineError(str(exc) or "nzb engine call failed") from exc


def health() -> dict:
    data = _wrap(package_client.get_json, PKG_ID, "/health", timeout=RESOLVE_TIMEOUT)
    if not isinstance(data, dict):
        raise NzbEngineError("NZB engine /health returned unusable payload")
    return data


def fetch_segment(message_id: str, server_name: str = "") -> bytes:
    """Fetch raw NNTP article body for a message_id.

    The engine returns base64-encoded body; caller must decode.
    """
    payload = {"message_id": message_id}
    if server_name:
        payload["server"] = server_name
    data = _wrap(package_client.post_json, PKG_ID, "/fetch", payload, timeout=CALL_TIMEOUT)
    if not isinstance(data, dict) or "body" not in data:
        raise NzbEngineError("NZB engine /fetch returned unusable payload")
    # Engine returns base64 string
    import base64
    try:
        return base64.b64decode(data["body"])
    except Exception as exc:
        raise NzbEngineError(f"Failed to decode segment body: {exc}") from exc


def decode_yenc(body: bytes) -> bytes:
    """Decode yEnc-encoded payload returned by engine."""
    # In current design engine does decode internally; keep stub for future.
    # For now, assume fetch returns decoded bytes.
    return body