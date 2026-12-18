"""Downloads — loopback client for the ``ethos-torrent-engine`` package (#169).

The local torrent engine (aria2c supervised over JSON-RPC) is a ``runtime: venv``
package; the core never imports it — it talks HTTP to its loopback port through
``services/package_client.py`` (contract: ``docs/download-providers.md``, package
README in ``ethos-packages/ethos-torrent-engine``). This module owns:

- ``add(uri|torrent_b64, dir, out)`` — queue a magnet/.torrent for a local
  download into a core-validated directory (202-style, returns the engine gid);
- ``status(gid)`` / ``files(gid)`` — progress polling the router mirrors into
  task fields;
- ``pause`` / ``resume`` / ``cancel`` / ``health`` — lifecycle and probe.

The destination directory must already exist and be scope-sanitized by the
caller (the engine only enforces "absolute, no ``..``"); path validation stays
in the core because the engine is loopback-only and this client is its only
caller.

Errors map to two exceptions the router turns into HTTP responses:
``TorrentEngineMissing`` (package not installed/running → 503 with an install
hint, same pattern as ``download_engine_client.ENGINE_MISSING``) and
``TorrentEngineError`` (the engine answered with an error or an unusable
payload → 502 / task error).
"""

import logging
from typing import Any

from backend.services import package_client

logger = logging.getLogger("ethos-nas.services.download_torrent_client")

PKG_ID = "ethos-torrent-engine"

ENGINE_MISSING = (
    'Lokalny silnik torrentów nie jest zainstalowany — '
    'zainstaluj pakiet "Torrent Engine" w Packages.'
)

# aria2 add/status are cheap loopback calls; /add only queues the download.
ADD_TIMEOUT = 30
CALL_TIMEOUT = 15
STATUS_TIMEOUT = 15


class TorrentEngineMissing(Exception):
    """The torrent engine package is not installed or not running."""


class TorrentEngineError(Exception):
    """The engine answered with an error or an unusable payload."""


def is_installed() -> bool:
    """True when the torrent engine package is installed and its service is alive."""
    return package_client.is_available(PKG_ID)


def _wrap(fn, *args, **kwargs) -> Any:
    """Run a package_client call, mapping its failures to Torrent* exceptions."""
    try:
        return fn(*args, **kwargs)
    except package_client.PackageUnavailable as exc:
        raise TorrentEngineMissing(str(exc) or ENGINE_MISSING) from exc
    except package_client.PackageCallError as exc:
        raise TorrentEngineError(str(exc) or "torrent engine call failed") from exc


def health() -> dict:
    """``{ok, version, aria2, torrents:{...}}`` — raises Torrent* on failure."""
    data = _wrap(package_client.get_json, PKG_ID, "/health", timeout=STATUS_TIMEOUT)
    if not isinstance(data, dict):
        raise TorrentEngineError("Torrent engine /health returned an unusable payload")
    return data


def add(uri: str = "", torrent_b64: str = "", directory: str = "", out: str = "") -> dict:
    """Queue one magnet/.torrent → ``{gid}``.

    Exactly one of ``uri`` (magnet link) or ``torrent_b64`` (base64 .torrent)
    is required. ``directory`` must be an existing absolute path (the caller
    owns scope); ``out`` is an optional sanitized file-name base — the engine
    creates ``<directory>/<out>/…`` for multi-file torrents.
    """
    payload: dict = {"dir": directory}
    if torrent_b64:
        payload["torrent_b64"] = torrent_b64
    elif uri:
        payload["uri"] = uri
    else:
        raise TorrentEngineError("Torrent engine /add needs a uri or torrent_b64")
    if out:
        payload["out"] = out
    data = _wrap(package_client.post_json, PKG_ID, "/add", payload, timeout=ADD_TIMEOUT)
    if not isinstance(data, dict) or not str(data.get("gid") or ""):
        raise TorrentEngineError("Torrent engine /add returned an unusable payload")
    return data


def status(gid: str) -> dict:
    """One progress snapshot → ``{downloads: [{gid, status, progress, …}], global}``."""
    data = _wrap(package_client.get_json, PKG_ID, "/status", timeout=STATUS_TIMEOUT, gid=gid)
    if not isinstance(data, dict):
        raise TorrentEngineError("Torrent engine /status returned an unusable payload")
    return data


def files(gid: str) -> list:
    """Per-file list → ``[{index, path, length, completed_length, selected}]``."""
    data = _wrap(package_client.get_json, PKG_ID, "/files", timeout=STATUS_TIMEOUT, gid=gid)
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise TorrentEngineError("Torrent engine /files returned an unusable payload")
    return data["files"]


def pause(gid: str) -> dict:
    """Best-effort pause — the engine keeps the gid for a later resume."""
    return _wrap(package_client.post_json, PKG_ID, "/pause", {"gid": gid}, timeout=CALL_TIMEOUT)


def resume(gid: str) -> dict:
    """Resume a paused engine download."""
    return _wrap(package_client.post_json, PKG_ID, "/resume", {"gid": gid}, timeout=CALL_TIMEOUT)


def cancel(gid: str) -> dict:
    """Best-effort cancel — the engine reports honestly what aria2 kept."""
    return _wrap(package_client.post_json, PKG_ID, "/cancel", {"gid": gid}, timeout=CALL_TIMEOUT)
