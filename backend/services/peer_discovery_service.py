"""EthOS peer discovery — find other EthOS servers on the LAN via mDNS.

Browses the `_ethos._tcp` service type with `avahi-browse --resolve --terminate`
(no root, no D-Bus writes). Pure standard library; everything is best-effort:
a missing avahi, a dead D-Bus daemon or a timeout degrades to
`{"available": false, "reason": ...}` instead of raising (same style as
`camera_discovery.py`).

Limitation (documented in docs/network-manager.md): mDNS multicast (5353/udp)
is link-local — discovery never crosses VLANs/routers.
"""

import logging
import re
import shutil
import socket
import subprocess
import time
from typing import Optional

logger = logging.getLogger("ethos-nas.services.peer_discovery_service")

SERVICE_TYPE = "_ethos._tcp"
BROWSE_TIMEOUT_S = 6.0
CACHE_TTL_S = 8.0

_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
# avahi-browse prints records as "+;iface;proto;name;regtype;domain" followed by
# indented "  key = [value ...]" lines; "=" withdraws a record.
_RECORD_RE = re.compile(r"^([+=-]);([^;]*);([^;]*);([^;]*);([^;]*);(.*)$")
_FIELD_RE = re.compile(r"^\s{2}(\w[\w-]*) = \[(.*)\]\s*$")

_cache: Optional[dict] = None
_cache_ts: float = 0.0


def _parse_txt(raw: str) -> dict[str, str]:
    """Parse an avahi `txt = [...]` value into a key→value dict."""
    txt: dict[str, str] = {}
    for token in re.findall(r'"((?:[^"\\]|\\.)*)"', raw):
        if "=" in token:
            key, _, value = token.partition("=")
            txt[key.strip()] = value.strip()
    return txt


def parse_avahi_browse(output: str) -> list[dict]:
    """Parse `avahi-browse -rt _ethos._tcp` output into raw peer records.

    Returns one dict per resolved `+` record: {name, hostname, address, port,
    txt}. Withdrawn (`=`/`-`) records are dropped. Pure — no I/O.
    """
    peers: list[dict] = []
    current: Optional[dict] = None
    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        if not line or line.startswith(("All records cached", "Found ")):
            continue
        record = _RECORD_RE.match(line)
        if record:
            marker, _iface, _proto, name, _regtype, _domain = record.groups()
            if marker == "+":
                current = {"name": name, "hostname": "", "address": "", "port": 0, "txt": {}}
                peers.append(current)
            else:  # "=" withdrawal (match by name) or "-" cache-fail
                if marker == "=":
                    peers[:] = [p for p in peers if p["name"] != name]
                current = None
            continue
        field = _FIELD_RE.match(line)
        if field and current is not None:
            key, value = field.group(1), field.group(2).strip()
            if key == "txt":
                current["txt"] = _parse_txt(value)
            elif key == "hostname":
                current["hostname"] = value.split()[0] if value else ""
            elif key == "address":
                addrs = [a for a in value.split() if _IPV4_RE.match(a)]
                if addrs and not current["address"]:
                    current["address"] = addrs[0]
            elif key == "port":
                try:
                    current["port"] = int(value.split()[0])
                except (ValueError, IndexError):
                    pass  # harmless: a malformed port just leaves this peer at port 0
    return peers


def _local_identity() -> tuple[set[str], set[str]]:
    """(hostnames, ipv4 addresses) that identify *this* EthOS server."""
    hostnames = set()
    ips = {"127.0.0.1"}
    try:
        full = socket.gethostname()
        hostnames.add(full.lower())
        hostnames.add(full.split(".")[0].lower())
    except OSError:
        pass  # harmless: hostname unknown — IP matching still flags the local server
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))  # no packet is sent
        ips.add(s.getsockname()[0])
    except OSError:
        pass  # harmless: offline host — 127.0.0.1 still identifies the local server
    finally:
        s.close()
    return hostnames, ips


def _unavailable(reason: str) -> dict:
    return {"available": False, "reason": reason, "peers": [], "scanned_at": time.time()}


def discover_peers(force: bool = False) -> dict:
    """Browse `_ethos._tcp` and return {available, reason?, peers, scanned_at}.

    Results are cached for CACHE_TTL_S seconds; `force=True` bypasses the cache
    (used by the UI Refresh button). Never raises.
    """
    global _cache, _cache_ts
    now = time.time()
    if not force and _cache is not None and (now - _cache_ts) < CACHE_TTL_S:
        return {**_cache, "cached": True}

    if shutil.which("avahi-browse") is None:
        result = _unavailable("avahi-browse is not installed on this server")
    else:
        try:
            proc = subprocess.run(
                ["avahi-browse", "--resolve", "--terminate", SERVICE_TYPE],
                capture_output=True,
                text=True,
                timeout=BROWSE_TIMEOUT_S,
            )
        except FileNotFoundError:
            result = _unavailable("avahi-browse is not installed on this server")
        except subprocess.TimeoutExpired:
            logger.warning("peer discovery: avahi-browse timed out after %.1fs", BROWSE_TIMEOUT_S)
            result = _unavailable("mDNS browse timed out — check the avahi daemon")
        except OSError as exc:
            logger.error("peer discovery: avahi-browse failed to start: %s", exc, exc_info=True)
            result = _unavailable(f"avahi-browse could not be started: {exc}")
        else:
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip().splitlines()
                detail = err[-1][:200] if err else f"exit code {proc.returncode}"
                logger.warning("peer discovery: avahi-browse failed: %s", detail)
                result = _unavailable(f"mDNS browse failed: {detail}")
            else:
                hostnames, ips = _local_identity()
                peers = []
                for rec in parse_avahi_browse(proc.stdout):
                    hostname = re.sub(r"\.local$", "", rec["hostname"] or rec["name"]).lower()
                    is_self = hostname in hostnames or rec["address"] in ips
                    peers.append(
                        {
                            "hostname": hostname,
                            "address": rec["address"],
                            "port": rec["port"],
                            "url": f"http://{rec['address']}:{rec['port']}" if rec["address"] and rec["port"] else "",
                            "version": rec["txt"].get("version", ""),
                            "self": is_self,
                        }
                    )
                peers.sort(key=lambda p: (not p["self"], p["hostname"]))
                result = {"available": True, "reason": None, "peers": peers, "scanned_at": now}

    _cache = result
    _cache_ts = now
    return dict(result)


def reset_cache() -> None:
    """Drop the discovery cache (tests)."""
    global _cache, _cache_ts
    _cache = None
    _cache_ts = 0.0
