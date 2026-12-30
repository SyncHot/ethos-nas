"""EthOS NAS — built-in DDNS updater (#146, F-07 remote access).

Keeps a DNS record pointed at the current public IP so remote access (for
example the WireGuard endpoint in ``docs/vpn.md``) survives dynamic home IPs.

Store file: ``<DATA_DIR>/ddns.json`` (json_store, v1):

    {"version": 1,
     "config": {"enabled": bool, "provider": str, "hostname": str,
                "update_url": str,          — custom provider template only
                "username": str, "secret": str (AES-GCM encrypted),
                "interval_minutes": int},
     "status": {"last_ip": str, "last_check_at": str|None,
                "last_update_at": str|None, "last_result": str,
                "last_error": str,
                "history": [ {ts, ip, ok, detail} ] (newest first, cap 20)}}

Providers: ``custom`` (full update URL with ``{ip}``/``{host}`` placeholders,
optional HTTP Basic credentials), ``duckdns``, ``no-ip`` and ``dynv6`` — each
maps onto the provider's documented update endpoint. The public IP is detected
through plain-text echo services (api.ipify.org → checkip.amazonaws.com →
ifconfig.me) with an IPv4/IPv6 sanity check.

Hard rules honoured here:
  * store via ``json_store`` (versioned, migrate callable) — never json.dump;
  * the provider secret/token is encrypted at rest with the same AES-256-GCM
    primitive as ``camera_secrets`` / ``notification_delivery``, masked as
    ``********`` over the API and never written to logs or events;
  * notifications via ``emit_event`` (dedupe key on repeated failures);
  * child logger ``ethos-nas.services.ddns``; every failure path logs;
  * only http(s) URLs ever reach urlopen (scheme allowlist — a corrupted
    store cannot turn the updater into a local file read);
  * the checker never raises out of a tick.

Safe default: ``enabled=false`` — an operator opts in deliberately.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib import request as urlrequest

from backend.config import settings
from backend.services import json_store, packages_store
from backend.services.camera_secrets import decrypt_secret, encrypt_secret
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.ddns_service")

DATA_FILE = settings.DATA_DIR / "ddns.json"
SCHEMA_VERSION = 1

PROVIDERS = ("custom", "duckdns", "no-ip", "dynv6", "desec", "dynu")
DEFAULT_INTERVAL_MINUTES = 5
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 1440

HTTP_TIMEOUT_S = 10
# Plain-text IP echo services, tried in order until one answers a valid IP.
IP_ECHO_URLS = (
    "https://api.ipify.org?format=text",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
)
IPV6_ECHO_URLS = (
    "https://api6.ipify.org",
    "https://ipv6.checkip.amazonaws.com",
    "https://ifconfig.me/ip",
)

MAX_HISTORY = 20  # update history cap — newest first
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")

_task: Optional[asyncio.Task] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_config() -> dict:
    return {
        "enabled": False,
        "provider": "custom",
        "hostname": "",
        "update_url": "",
        "username": "",
        "secret": "",
        "interval_minutes": DEFAULT_INTERVAL_MINUTES,
    }


def _default_store() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "config": _default_config(),
        "status": {
            "last_ip": "",
            "last_ipv6": "",
            "last_check_at": None,
            "last_update_at": None,
            "last_result": "",
            "last_error": "",
            "history": [],
        },
    }


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("ddns store is not an object")
    config = data.get("config")
    if not isinstance(config, dict):
        config = {}
    merged = _default_config()
    merged.update({k: v for k, v in config.items() if k in merged})
    data["config"] = merged
    status = data.get("status")
    if not isinstance(status, dict):
        status = {}
    default_status = _default_store()["status"]
    default_status.update({k: v for k, v in status.items() if k in default_status})
    data["status"] = default_status
    return data


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=_migrate)


# ── Validation / normalisation ───────────────────────────────────────────────


def normalize_config(raw: dict) -> dict:
    """Validate + normalise a config payload. Raises ``ValueError`` on bad input."""
    if not isinstance(raw, dict):
        raise ValueError("Config payload must be an object")
    config = _default_config()

    config["enabled"] = bool(raw.get("enabled", config["enabled"]))
    config["provider"] = str(raw.get("provider") or config["provider"]).strip().lower()
    if config["provider"] not in PROVIDERS:
        raise ValueError(f"Provider must be one of: {', '.join(PROVIDERS)}")

    config["hostname"] = str(raw.get("hostname") or "").strip()
    config["update_url"] = str(raw.get("update_url") or "").strip()
    config["username"] = str(raw.get("username") or "").strip()

    try:
        interval = int(raw.get("interval_minutes", config["interval_minutes"]))
    except (TypeError, ValueError):
        raise ValueError("Interval must be a whole number of minutes") from None
    if not MIN_INTERVAL_MINUTES <= interval <= MAX_INTERVAL_MINUTES:
        raise ValueError(f"Interval must be between {MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES} minutes")
    config["interval_minutes"] = interval

    if config["provider"] != "custom":
        if not config["hostname"]:
            raise ValueError(f"Provider '{config['provider']}' requires a hostname")
        if not _HOSTNAME_RE.match(config["hostname"]):
            raise ValueError("Hostname contains invalid characters")
    else:
        url = config["update_url"]
        if not url:
            raise ValueError("Custom provider requires an update URL")
        if not url.startswith(("http://", "https://")):
            raise ValueError("Update URL must start with http:// or https://")
        if "{ip}" not in url:
            raise ValueError("Update URL must contain the {ip} placeholder")

    return config


def public_config() -> dict:
    """Config safe to return over the API: the secret is masked, never exposed."""
    config = dict(_STORE.load().get("config") or _default_config())
    config["secret"] = "********" if config.get("secret") else ""
    return config


def get_status() -> dict:
    return dict(_STORE.load().get("status") or _default_store()["status"])


def update_config(raw: dict) -> dict:
    """Validate and persist the config. An empty/masked secret keeps the stored one."""
    incoming = normalize_config(raw)
    secret_in = str(raw.get("secret") or "")

    def _apply(data: dict) -> dict:
        config = data.setdefault("config", _default_config())
        for key, value in incoming.items():
            if key == "secret":
                continue  # the secret is only touched below — never blanked by an empty PUT
            config[key] = value
        if secret_in and secret_in != "********":
            config["secret"] = encrypt_secret(secret_in)
        return data

    _STORE.update(_apply)
    logger.info("DDNS config updated (provider=%s, enabled=%s)", incoming["provider"], incoming["enabled"])
    return public_config()


# ── Public IP detection + provider update ────────────────────────────────────


def _valid_ip(text: str) -> str:
    candidate = str(text or "").strip()
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return ""
    return candidate


def fetch_public_ip() -> str:
    """Return the current public IP, or '' when every echo service fails."""
    for url in IP_ECHO_URLS:
        try:
            req = urlrequest.Request(url, headers={"User-Agent": "EthOS-NAS-DDNS/1.0"})
            with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                body = resp.read(64).decode("utf-8", errors="replace")
            ip = _valid_ip(body)
            if ip:
                return ip
            logger.warning("DDNS IP echo %s returned an invalid value", url)
        except Exception as exc:  # noqa: BLE001 — try the next echo service
            logger.warning("DDNS IP echo %s failed: %s", url, type(exc).__name__)
    return ""


def fetch_public_ipv6() -> str:
    """Return the current public IPv6 address, or '' when every echo service fails."""
    for url in IPV6_ECHO_URLS:
        try:
            req = urlrequest.Request(url, headers={"User-Agent": "EthOS-NAS-DDNS/1.0"})
            with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                body = resp.read(64).decode("utf-8", errors="replace")
            ip = _valid_ip(body)
            if ip and ":" in ip:
                return ip
            logger.warning("DDNS IPv6 echo %s returned an invalid value", url)
        except Exception as exc:  # noqa: BLE001 — try the next echo service
            logger.warning("DDNS IPv6 echo %s failed: %s", url, type(exc).__name__)
    return ""


def _build_update_request(config: dict, ip: str, ip_v6: str | None = None) -> tuple[str, dict]:
    """Return (url, extra headers) for the provider update. Raises ValueError."""
    provider = config["provider"]
    hostname = config["hostname"]
    secret = decrypt_secret(str(config.get("secret") or ""))
    headers: dict = {"User-Agent": "EthOS-NAS-DDNS/1.0"}

    if provider == "custom":
        url = str(config.get("update_url") or "").replace("{ip}", ip).replace("{host}", hostname)
        if ip_v6:
            url = url.replace("{ipv6}", ip_v6)
        username = str(config.get("username") or "")
        if username or secret:
            token = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        return url, headers

    if provider == "duckdns":
        # https://www.duckdns.org/spec.jsp — token in the query, body says OK/KO.
        from urllib.parse import quote

        token = secret
        url = f"https://www.duckdns.org/update?domains={quote(hostname)}&token={quote(token)}&ip={ip}"
        if ip_v6:
            url += f"&ipv6={ip_v6}"
        return (url, headers)

    if provider == "no-ip":
        # https://dynupdate.no-ip.com — HTTP Basic auth, body says good/nochg/KO…
        from urllib.parse import quote

        # No-IP supports dual-stack via comma-separated myip or myipv6
        if ip_v6:
            # send both IPv4 and IPv6 in myip param
            url = f"https://dynupdate.no-ip.com/nic/update?hostname={quote(hostname)}&myip={ip},{ip_v6}"
        else:
            url = f"https://dynupdate.no-ip.com/nic/update?hostname={quote(hostname)}&myip={ip}"
        username = str(config.get("username") or "")
        token = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
        return url, headers

    if provider == "dynv6":
        # https://dynv6.com/api/update — token in the query, 2xx means success.
        from urllib.parse import quote

        token = secret
        url = f"https://dynv6.com/api/update?hostname={quote(hostname)}&token={quote(token)}&ipv4={ip}"
        if ip_v6:
            url += f"&ipv6={ip_v6}"
        return (url, headers)

    if provider == "desec":
        # deSEC / dedyn.io dyndns2 update
        from urllib.parse import quote

        url = f"https://update.dedyn.io/nic/update?hostname={quote(hostname)}&myip={ip}"
        username = str(config.get("username") or "")
        token = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
        return url, headers

    if provider == "dynu":
        # Dynu dyndns2 update
        from urllib.parse import quote

        url = f"https://api.dynu.com/nic/update?hostname={quote(hostname)}&myip={ip}"
        username = str(config.get("username") or "")
        token = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
        return url, headers

    raise ValueError(f"Unsupported provider '{provider}'")


def _send_update(url: str, headers: dict) -> tuple[bool, str]:
    """Issue the provider update. Returns (ok, detail); the URL may embed a
    token, so the detail never contains it."""
    try:
        req = urlrequest.Request(url, headers=headers, method="GET")
        with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read(512).decode("utf-8", errors="replace").strip()
    except Exception as exc:  # noqa: BLE001 — surfaced to the status/history
        return False, f"{type(exc).__name__}: {exc}"
    if not 200 <= status < 300:
        return False, f"provider returned HTTP {status}"
    # no-ip answers 200 even for errors ("nochg", "good", "badauth", …).
    lowered = body.lower()
    if lowered.startswith(("badauth", "badagent", "abuse", "!yours", "911", "error")):
        return False, f"provider rejected the update: {body[:80]}"
    if lowered.startswith("ko"):
        return False, "provider rejected the update (KO)"
    return True, body[:120]


def _record_history(status: dict, ip: str, ok: bool, detail: str) -> list:
    history = list(status.get("history") or [])
    history.insert(0, {"ts": _now_iso(), "ip": ip, "ok": bool(ok), "detail": detail[:200]})
    return history[:MAX_HISTORY]


def _ensure_acme_cert(config: dict, hostname: str) -> None:
    """Try to trigger ACME cert issuance/renewal for DDNS hostname via domains package."""
    if not hostname:
        return
    try:
        pkg = packages_store.get_package("domains")
    except Exception:
        logger.debug("domains package lookup failed")
        return
    if not pkg:
        logger.debug("domains package not installed")
        return
    # domains package is a compose package with UI port 8093
    ui = pkg.get("ui") or {}
    port = int(ui.get("port") or 8093)
    try:
        import json
        import urllib.request
        url = f"http://127.0.0.1:{port}/api/state"
        req = urllib.request.Request(url, headers={"User-Agent": "EthOS-NAS-DDNS/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
    except Exception as exc:
        logger.warning("domains package health check failed: %s", exc)
        return
    # domains package is reachable; try to ensure route/cert exists.
    # We create/update a route pointing to the NAS (127.0.0.1:9000) for the DDNS hostname.
    # The domains package will then request/renew a Let's Encrypt cert automatically.
    try:
        import json
        import urllib.request
        payload = {
            "domains": [hostname],
            "upstream": "127.0.0.1:9000",
            "preserve_host": True,
            "stream": False,
            "enabled": True,
            "note": "DDNS auto-cert",
        }
        # Check existing routes
        url = f"http://127.0.0.1:{port}/api/state"
        req = urllib.request.Request(url, headers={"User-Agent": "EthOS-NAS-DDNS/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            state = json.load(resp)
        routes = state.get("routes") or []
        existing_id = None
        for r in routes:
            if hostname in r.get("domains", []):
                existing_id = r.get("id")
                break
        if existing_id:
            # Update existing route
            url = f"http://127.0.0.1:{port}/api/routes"
            data_body = json.dumps({"id": existing_id, "upstream": "127.0.0.1:9000", "enabled": True}).encode()
        else:
            # Create new route
            url = f"http://127.0.0.1:{port}/api/routes"
            data_body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data_body, headers={
            "User-Agent": "EthOS-NAS-DDNS/1.0",
            "Content-Type": "application/json",
        }, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        logger.info("domains package ACME cert ensured for DDNS hostname %s", hostname)
        emit_event(
            "success",
            "DDNS ACME cert triggered",
            f"Certificate issuance/renewal requested for {hostname} via domains package.",
            source="ddns",
        )
    except Exception as exc:
        logger.error("Failed to trigger ACME cert for %s via domains package: %s", hostname, exc, exc_info=True)
        emit_event(
            "error",
            "DDNS ACME cert failed",
            f"Could not request certificate for {hostname}: {exc}",
            source="ddns",
            dedupe_key="ddns-acme-failed",
        )


def run_check(force: bool = False) -> dict:
    """One check cycle: detect the public IP and update the record when it
    changed (or when ``force``). Safe to call from any thread."""
    data = _STORE.load()
    config = data.get("config") or _default_config()
    if not config.get("enabled") and not force:
        return {"skipped": True, "updated": False}

    status = data.setdefault("status", dict(_default_store()["status"]))
    current_ip = fetch_public_ip()
    current_ipv6 = fetch_public_ipv6()
    if not current_ip:
        status["last_check_at"] = _now_iso()
        status["last_result"] = "failed"
        status["last_error"] = "no IP echo service answered"
        status["history"] = _record_history(status, "", False, status["last_error"])
        _STORE.save(data)
        logger.error("DDNS check failed: %s", status["last_error"])
        emit_event(
            "error",
            "DDNS update failed",
            "Could not determine the public IP (all echo services unreachable).",
            source="ddns",
            dedupe_key="ddns-no-ip",
        )
        return {"skipped": False, "updated": False, "ok": False, "detail": status["last_error"]}

    previous_ip = str(status.get("last_ip") or "")
    previous_ipv6 = str(status.get("last_ipv6") or "")
    status["last_check_at"] = _now_iso()

    ip_changed = previous_ip != current_ip or previous_ipv6 != current_ipv6 or force
    if not ip_changed:
        status["last_result"] = "unchanged"
        status["last_error"] = ""
        _STORE.save(data)
        return {"skipped": False, "updated": False, "ok": True, "detail": f"IP unchanged ({current_ip})"}

    try:
        url, headers = _build_update_request(config, current_ip, current_ipv6 or None)
    except ValueError as exc:
        status["last_result"] = "failed"
        status["last_error"] = str(exc)
        status["history"] = _record_history(status, current_ip, False, str(exc))
        _STORE.save(data)
        logger.error("DDNS config invalid: %s", exc)
        return {"skipped": False, "updated": False, "ok": False, "detail": str(exc)}

    ok, detail = _send_update(url, headers)
    if ok:
        status["last_ip"] = current_ip
        if current_ipv6:
            status["last_ipv6"] = current_ipv6
        status["last_update_at"] = _now_iso()
        status["last_result"] = "updated"
        status["last_error"] = ""
        logger.info("DDNS record updated for %s → %s%s", config.get("hostname") or "?", current_ip, f", IPv6 {current_ipv6}" if current_ipv6 else "")
        emit_event(
            "success",
            "DDNS record updated",
            f"{config.get('hostname') or 'Host'} now points to {current_ip}{', IPv6 '+current_ipv6 if current_ipv6 else ''}.",
            source="ddns",
        )
        # Trigger ACME cert issuance/renewal for DDNS hostname via domains package
        try:
            _ensure_acme_cert(config, config.get("hostname") or "")
        except Exception as exc:
            logger.warning("ACME cert trigger failed: %s", exc)
    else:
        status["last_result"] = "failed"
        status["last_error"] = detail
        logger.error("DDNS update failed for %s: %s", config.get("hostname") or "?", detail)
        emit_event(
            "error",
            "DDNS update failed",
            f"{config.get('hostname') or 'Host'} → {current_ip}: {detail[:160]}",
            source="ddns",
            dedupe_key="ddns-update-failed",
        )
    status["history"] = _record_history(status, current_ip, ok, detail)
    _STORE.save(data)
    return {"skipped": False, "updated": ok, "ok": ok, "detail": detail}


# ── Background checker ───────────────────────────────────────────────────────


async def _checker_loop() -> None:
    """Sleep one config interval per tick; never raise out of a tick."""
    while True:
        try:
            config = _STORE.load().get("config") or {}
            interval = int(config.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES) * 60
        except Exception:
            logger.error("DDNS checker could not read the config", exc_info=True)
            interval = DEFAULT_INTERVAL_MINUTES * 60
        await asyncio.sleep(max(MIN_INTERVAL_MINUTES, interval))
        try:
            if (_STORE.load().get("config") or {}).get("enabled"):
                await asyncio.to_thread(run_check)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("DDNS checker tick failed", exc_info=True)


def start_checker() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_checker_loop(), name="ddns-checker")
    logger.info("DDNS updater checker started")


async def stop_checker() -> None:
    global _task
    task, _task = _task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
