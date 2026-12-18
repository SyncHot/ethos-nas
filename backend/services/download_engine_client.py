"""Downloads — loopback client for the ``ethos-download-engine`` package (#170).

The engine (yt-dlp + optional ffmpeg) is a ``runtime: venv`` package; the core
never imports it — it talks HTTP to its loopback port through
``services/package_client.py`` (contract: ``docs/download-sources.md`` §Phase 6,
package README in ``ethos-packages/ethos-download-engine``). This module owns:

- ``resolve(url)`` — metadata + whether a single direct HTTP(S) URL exists
  (``direct: true``), so the router can create a plain ``http`` task instead of
  delegating;
- ``start_download(url, dir, stem)`` — delegate a streaming/extractor download
  to the engine (202 + id), then ``status(id)`` polling for progress sync;
- ``cancel(id)`` / ``health()`` — best-effort cancel and availability probe.

URL validation and the private-address/SSRF guard stay in the core (the engine
is loopback-only and this client is its only caller); the destination directory
must already exist and be scope-sanitized by the caller.

Errors map to two exceptions the router turns into HTTP responses:
``EngineMissing`` (package not installed/running → 503 with an install hint,
same pattern as ``ytdlp_service.ENGINE_MISSING``) and ``EngineError`` (the
engine answered with an error or an unusable payload → 502).
"""

import logging
from typing import Any

from backend.services import package_client

logger = logging.getLogger("ethos-nas.services.download_engine_client")

PKG_ID = "ethos-download-engine"

ENGINE_MISSING = 'Silnik pobierania strumieni nie jest zainstalowany — zainstaluj pakiet "Download Engine" w Packages.'

# yt-dlp extraction of a page/playlist can be slow; status polling is cheap.
RESOLVE_TIMEOUT = 90
CALL_TIMEOUT = 30
STATUS_TIMEOUT = 15


class EngineMissing(Exception):
    """The download engine package is not installed or not running."""


class EngineError(Exception):
    """The engine answered with an error or an unusable payload."""


def is_installed() -> bool:
    """True when the engine package is installed and its service is alive."""
    return package_client.is_available(PKG_ID)


def _wrap(fn, *args, **kwargs) -> Any:
    """Run a package_client call, mapping its failures to Engine* exceptions."""
    try:
        return fn(*args, **kwargs)
    except package_client.PackageUnavailable as exc:
        raise EngineMissing(str(exc) or ENGINE_MISSING) from exc
    except package_client.PackageCallError as exc:
        raise EngineError(str(exc) or "download engine call failed") from exc


def health() -> dict:
    """``{ok, version, yt_dlp, ffmpeg, active}`` — raises Engine* on failure."""
    data = _wrap(package_client.get_json, PKG_ID, "/health", timeout=STATUS_TIMEOUT)
    if not isinstance(data, dict):
        raise EngineError("Engine /health returned an unusable payload")
    return data


def resolve(url: str) -> dict:
    """Resolve one URL → metadata + ``direct``/``url`` decision data.

    Raises ``EngineMissing`` / ``EngineError``; the caller validates the
    resolved direct URL (scheme + private-address guard) before using it.
    """
    data = _wrap(package_client.post_json, PKG_ID, "/resolve", {"url": url}, timeout=RESOLVE_TIMEOUT)
    if not isinstance(data, dict) or not str(data.get("id") or ""):
        raise EngineError("Engine /resolve returned an unusable payload")
    return data


def start_download(url: str, directory: str, stem: str = "") -> dict:
    """Delegate a download to the engine → ``{id, status}`` (202, async).

    ``directory`` must be an existing absolute path (the caller owns scope);
    ``stem`` is an optional sanitized file-name base.
    """
    payload = {"url": url, "dir": directory}
    if stem:
        payload["stem"] = stem
    data = _wrap(package_client.post_json, PKG_ID, "/download", payload, timeout=CALL_TIMEOUT)
    if not isinstance(data, dict) or not str(data.get("id") or ""):
        raise EngineError("Engine /download returned an unusable payload")
    return data


def status(download_id: str) -> dict:
    """One progress snapshot: ``status``, bytes, speed, eta, path, error…"""
    data = _wrap(package_client.get_json, PKG_ID, "/status", timeout=STATUS_TIMEOUT, id=download_id)
    if not isinstance(data, dict):
        raise EngineError("Engine /status returned an unusable payload")
    return data


def cancel(download_id: str) -> dict:
    """Best-effort cancel — the record ends as ``cancelled`` on its next tick."""
    return _wrap(package_client.post_json, PKG_ID, "/cancel", {"id": download_id}, timeout=STATUS_TIMEOUT)
