"""Read-only UPS (NUT) status for the Overview card (#179).

EthOS never installs or configures NUT — this module only *reports* what the
NUT client binary (`upsc`) says, so a power cut is visible before it becomes
an ungraceful shutdown. The shutdown policy is a separate concern (parent
EPIC #145, child B); this is surface 1 of 3: visibility.

Hard rules honoured here:
  * subprocess with argument lists only — never `shell=True`;
  * every call bounded by ``UPSC_TIMEOUT``;
  * child logger ``ethos-nas.services.ups``, failures logged with exc_info;
  * a missing/broken NUT is a clean ``{"available": false}`` state, never a 500.

Results are cached briefly (``CACHE_SECONDS``) because the Overview polls;
the probe shells out twice (``upsc -l`` + ``upsc <device>``).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time

from backend.config import settings

logger = logging.getLogger("ethos-nas.services.ups_service")

CACHE_SECONDS = 30.0
UPSC_TIMEOUT = 5

# NUT `ups.status` tokens → human label. First match wins; the raw token list
# is still returned so the UI can show details the label cannot express.
_STATUS_LABELS: tuple[tuple[str, str], ...] = (
    ("FSD", "Forced shutdown"),
    ("COMMFAULT", "Communication fault"),
    ("RB", "Replace battery"),
    ("LB", "Low battery"),
    ("OB", "On battery"),
    ("DISCHRG", "Discharging"),
    ("BYP", "Bypass"),
    ("CHRG", "Charging"),
    ("OL", "On line"),
)

_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def _upsc_bin() -> str:
    """Resolve the `upsc` binary: configured path first, then PATH."""
    configured = (settings.UPS_UPSC_BIN or "").strip()
    if configured:
        if os.path.isabs(configured):
            # An absolute path that is not there is "not installed", not an error.
            return configured if os.path.exists(configured) else ""
        found = shutil.which(configured)
        if found:
            return found
        return ""  # configured but not on PATH — treated as "not installed"
    return shutil.which("upsc") or ""


def _run_upsc(args: list[str]) -> subprocess.CompletedProcess:
    """Run `upsc` with an argument list and a hard timeout (never a shell)."""
    return subprocess.run(  # noqa: S603 — argument list only, no shell
        [_upsc_bin(), *args],
        capture_output=True,
        text=True,
        timeout=UPSC_TIMEOUT,
        check=False,
    )


def _parse_vars(text: str) -> dict[str, str]:
    """Parse `upsc` output (`key: value` lines) into a dict."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


def _status_label(status: str) -> str:
    tokens = [t for t in status.split() if t]
    for token, label in _STATUS_LABELS:
        if token in tokens:
            return label
    return status or "Unknown"


def _number(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "", "-1", "N/A") else None
    except (TypeError, ValueError):
        return None


def _probe_uncached() -> dict:
    """One fresh probe. Never raises — every failure maps to available=False."""
    binary = _upsc_bin()
    if not binary:
        return {"available": False, "reason": "nut-not-installed"}
    try:
        listing = _run_upsc(["-l"])
    except (OSError, subprocess.SubprocessError):
        logger.error("upsc -l failed to run", exc_info=True)
        return {"available": False, "reason": "probe-failed"}
    if listing.returncode != 0:
        # upsc exits non-zero when no device is configured or nut-server is down.
        return {"available": False, "reason": "no-device"}
    devices = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
    if not devices:
        return {"available": False, "reason": "no-device"}
    device = devices[0]
    try:
        status_run = _run_upsc([device])
    except (OSError, subprocess.SubprocessError):
        logger.error("upsc %s failed to run", device, exc_info=True)
        return {"available": False, "reason": "probe-failed"}
    if status_run.returncode != 0:
        logger.warning("upsc %s exited %s — treating as no device", device, status_run.returncode)
        return {"available": False, "reason": "no-device"}
    variables = _parse_vars(status_run.stdout)
    status = variables.get("ups.status", "")
    return {
        "available": True,
        "device": device,
        "status": status,
        "status_label": _status_label(status),
        "battery_percent": _number(variables.get("battery.charge") or variables.get("battery.percent")),
        "load_percent": _number(variables.get("ups.load")),
        "runtime_seconds": _number(variables.get("battery.runtime")),
        "test_result": variables.get("ups.test.result"),
        "test_date": variables.get("ups.test.date"),
    }


def probe(refresh: bool = False) -> dict:
    """Cached UPS status snapshot (see ``_probe_uncached`` for the shape)."""
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get("value")
        if not refresh and cached is not None and now - _CACHE.get("ts", 0.0) < CACHE_SECONDS:
            return cached
    value = _probe_uncached()
    with _CACHE_LOCK:
        _CACHE["value"] = value
        _CACHE["ts"] = time.monotonic()
    return value


def reset_cache() -> None:
    """Drop the cached probe (tests, and after a NUT install/unplug)."""
    with _CACHE_LOCK:
        _CACHE.clear()
