"""EthOS NAS — Off-device notification delivery (SMTP + webhook).

Extends the global Notification Center (`notifications_service.emit_event`)
with two external channels so events that matter while away (backup finished,
disk warnings, firewall bans) also leave the box:

- **SMTP** — host/port/TLS/auth + sender/recipient list (`smtplib`).
- **Webhook** — a bot URL; `telegram` posts `{chat_id, text}` to the bot
  `sendMessage` URL, `discord` posts `{content}`, `generic` posts a JSON
  event object.

Store file: `<DATA_DIR>/notification_delivery.json` (json_store, v1):

    {"version": 1,
     "smtp":    {"enabled", "host", "port", "security", "username",
                 "password" (AES-GCM encrypted), "from_addr", "to_addrs"},
     "webhook": {"enabled", "url", "style", "chat_id"},
     "sources": [str],          — event `source` values forwarded to channels
     "deliveries": [ {ts, channel, target, ok, error} ] (newest first, cap 20)}

Threading: `emit_event` calls `dispatch(event)` which only enqueues; a lazy
daemon worker thread performs the sends. Delivery must never raise into the
reporting subsystem and never block it. The SMTP password is encrypted at rest
with the same AES-256-GCM primitive as `camera_secrets` (key derived from the
appliance JWT secret) and is never returned by the API or written to logs;
webhook URLs (which may embed a bot token) are masked in the delivery log.

Failed deliveries are recorded with the error detail in `deliveries` (surfaced
in Settings → Alerts) and logged via `logger.error` so they also reach the
Logs viewer (`events.jsonl`) — never silently dropped.
"""

import base64
import hashlib
import json
import logging
import queue
import smtplib
import ssl
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from os import urandom
from typing import Any
from urllib import request as urlrequest

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.notification_delivery")

STORE_PATH = settings.DATA_DIR / "notification_delivery.json"
SCHEMA_VERSION = 2

MAX_DELIVERIES = 20  # delivery log cap — newest first
MAX_SOURCES = 50
QUEUE_MAXSIZE = 100  # bounded backlog; overflow drops oldest + logs
SMTP_TIMEOUT_S = 15
WEBHOOK_TIMEOUT_S = 10

SECURITIES = ("none", "starttls", "ssl")
STYLES = ("telegram", "discord", "generic")

_MAGIC = b"ETHOS-NOTIFDEL1\x00"
_KEY_INFO = b"ethos-notification-delivery:"

# Event sources this service never forwards (its own failures are logged, not
# re-emitted as notifications — that would recurse).
_NEVER_FORWARD = {"notifications"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key() -> bytes:
    return hashlib.sha256(_KEY_INFO + str(settings.JWT_SECRET).encode("utf-8")).digest()


def _encrypt(plain: str) -> str:
    value = str(plain or "")
    if not value:
        return ""
    nonce = urandom(12)
    blob = _MAGIC + nonce + AESGCM(_key()).encrypt(nonce, value.encode("utf-8"), None)
    return base64.urlsafe_b64encode(blob).decode("ascii")


def _decrypt(stored: str) -> str:
    raw = str(stored or "")
    if not raw:
        return ""
    try:
        blob = base64.urlsafe_b64decode(raw.encode("ascii"))
        if not blob.startswith(_MAGIC):
            return ""
        nonce, ciphertext = blob[len(_MAGIC) : len(_MAGIC) + 12], blob[len(_MAGIC) + 12 :]
        return AESGCM(_key()).decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception:  # noqa: BLE001 — wrong/rotated key or corrupt blob
        return ""


def _default_store() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "smtp": {
            "enabled": False,
            "host": "",
            "port": 587,
            "security": "starttls",
            "username": "",
            "password": "",
            "from_addr": "",
            "to_addrs": [],
        },
        "webhook": {
            "enabled": False,
            "url": "",
            "style": "telegram",
            "chat_id": "",
        },
        "ntfy": {
            "enabled": False,
            "topic": "",
            "token": "",
            "priority": "4",
            "tags": "",
            "quiet_hours_start": "",
            "quiet_hours_end": "",
        },
        # Sensible defaults; nothing is sent until a channel is enabled.
        "sources": ["backup", "firewall"],
        "deliveries": [],
    }


def _migrate(from_version: int, to_version: int, data: Any) -> Any:
    if not isinstance(data, dict):
        raise ValueError("notification delivery store is not an object")
    base = _default_store()
    for section in ("smtp", "webhook", "ntfy"):
        incoming = data.get(section)
        if isinstance(incoming, dict):
            base[section].update({k: v for k, v in incoming.items() if k in base[section]})
    if isinstance(data.get("sources"), list):
        base["sources"] = [str(s) for s in data["sources"] if str(s).strip()][:MAX_SOURCES]
    if isinstance(data.get("deliveries"), list):
        base["deliveries"] = data["deliveries"][:MAX_DELIVERIES]
    return base


_STORE = json_store.get(STORE_PATH, _default_store, version=SCHEMA_VERSION, migrate=_migrate)

_QUEUE: "queue.Queue[dict]" = queue.Queue(maxsize=QUEUE_MAXSIZE)
_WORKER: threading.Thread | None = None
_WORKER_LOCK = threading.Lock()


# ── Config access ────────────────────────────────────────────────────────────


def get_config() -> dict:
    """Full internal config (contains the encrypted password). Admin API only."""
    return _STORE.load()


def masked_config() -> dict:
    """Config safe to return over the API: the SMTP password is masked."""
    cfg = get_config()
    out = {
        "smtp": dict(cfg.get("smtp") or {}),
        "webhook": dict(cfg.get("webhook") or {}),
        "ntfy": dict(cfg.get("ntfy") or {}),
        "sources": list(cfg.get("sources") or []),
        "deliveries": list(cfg.get("deliveries") or [])[:MAX_DELIVERIES],
    }
    out["smtp"]["password"] = "********" if out["smtp"].get("password") else ""
    return out


def _clean_str(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def save_config(payload: dict) -> dict:
    """Validate and persist a config update. Returns the masked config.

    An empty/masked SMTP password keeps the stored one (the UI never sees it).
    Raises `ValueError` with a user-facing detail on invalid input.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    incoming_smtp = payload.get("smtp") or {}
    incoming_hook = payload.get("webhook") or {}
    incoming_ntfy = payload.get("ntfy") or {}
    if not isinstance(incoming_smtp, dict) or not isinstance(incoming_hook, dict) or not isinstance(incoming_ntfy, dict):
        raise ValueError("smtp/webhook/ntfy sections must be objects")

    current = get_config()
    smtp = dict(current["smtp"])
    smtp["enabled"] = bool(incoming_smtp.get("enabled"))
    smtp["host"] = _clean_str(incoming_smtp.get("host"), 253)
    try:
        smtp["port"] = int(incoming_smtp.get("port") or 587)
    except (TypeError, ValueError):
        raise ValueError("smtp.port must be a number") from None
    if not 1 <= smtp["port"] <= 65535:
        raise ValueError("smtp.port must be between 1 and 65535")
    security = _clean_str(incoming_smtp.get("security"), 20).lower() or "starttls"
    if security not in SECURITIES:
        raise ValueError(f"smtp.security must be one of {', '.join(SECURITIES)}")
    smtp["security"] = security
    smtp["username"] = _clean_str(incoming_smtp.get("username"), 200)
    password_in = str(incoming_smtp.get("password") or "")
    if password_in and password_in != "********":
        smtp["password"] = _encrypt(password_in)
    smtp["from_addr"] = _clean_str(incoming_smtp.get("from_addr"), 253)
    to_addrs = incoming_smtp.get("to_addrs")
    if to_addrs is None:
        to_addrs = []  # partial payload: a missing list means empty; the
        # enabled-check below still refuses an enabled SMTP without recipients
    if not isinstance(to_addrs, list):
        raise ValueError("smtp.to_addrs must be a list")
    smtp["to_addrs"] = [_clean_str(a, 253) for a in to_addrs if _clean_str(a, 253)][:10]

    if smtp["enabled"]:
        if not smtp["host"]:
            raise ValueError("smtp.host is required when SMTP is enabled")
        if not smtp["from_addr"]:
            raise ValueError("smtp.from_addr is required when SMTP is enabled")
        if not smtp["to_addrs"]:
            raise ValueError("smtp.to_addrs needs at least one recipient")

    webhook = dict(current["webhook"])
    webhook["enabled"] = bool(incoming_hook.get("enabled"))
    webhook["url"] = _clean_str(incoming_hook.get("url"), 500)
    style = _clean_str(incoming_hook.get("style"), 20).lower() or "telegram"
    if style not in STYLES:
        raise ValueError(f"webhook.style must be one of {', '.join(STYLES)}")
    webhook["style"] = style
    webhook["chat_id"] = _clean_str(incoming_hook.get("chat_id"), 100)
    if webhook["enabled"]:
        if not webhook["url"].startswith(("http://", "https://")):
            raise ValueError("webhook.url must start with http:// or https://")
        if style == "telegram" and not webhook["chat_id"]:
            raise ValueError("webhook.chat_id is required for the Telegram style")

    ntfy = dict(current["ntfy"])
    ntfy["enabled"] = bool(incoming_ntfy.get("enabled"))
    ntfy["topic"] = _clean_str(incoming_ntfy.get("topic"), 200)
    ntfy["token"] = _clean_str(incoming_ntfy.get("token"), 500)
    ntfy["priority"] = _clean_str(incoming_ntfy.get("priority"), 10)
    ntfy["tags"] = _clean_str(incoming_ntfy.get("tags"), 500)
    ntfy["quiet_hours_start"] = _clean_str(incoming_ntfy.get("quiet_hours_start"), 5)
    ntfy["quiet_hours_end"] = _clean_str(incoming_ntfy.get("quiet_hours_end"), 5)
    if ntfy["enabled"] and not ntfy["topic"]:
        raise ValueError("ntfy.topic is required when ntfy is enabled")

    sources_in = payload.get("sources")
    if not isinstance(sources_in, list):
        raise ValueError("sources must be a list")
    sources: list[str] = []
    for raw in sources_in:
        name = _clean_str(raw, 60)
        if name and name not in _NEVER_FORWARD and name not in sources:
            sources.append(name)
        if len(sources) >= MAX_SOURCES:
            break

    def _mutate(store: dict) -> dict:
        store["smtp"] = smtp
        store["webhook"] = webhook
        store["ntfy"] = ntfy
        store["sources"] = sources
        return store

    _STORE.update(_mutate)
    logger.info(
        "notification delivery config updated (smtp=%s webhook=%s ntfy=%s sources=%d)",
        smtp["enabled"],
        webhook["enabled"],
        ntfy["enabled"],
        len(sources),
    )
    return masked_config()


# ── Delivery log ─────────────────────────────────────────────────────────────


def _mask_url(url: str) -> str:
    """Keep scheme://host, drop the path — bot tokens live in the path."""
    raw = str(url or "")
    if "://" not in raw:
        return ""
    scheme, _, rest = raw.partition("://")
    host = rest.split("/", 1)[0]
    return f"{scheme}://{host}"


def _record(channel: str, target: str, ok: bool, error: str = "") -> None:
    entry = {"ts": _now_iso(), "channel": channel, "target": target, "ok": bool(ok), "error": str(error or "")[:300]}

    def _mutate(store: dict) -> None:
        entries = store.setdefault("deliveries", [])
        entries.insert(0, entry)
        del entries[MAX_DELIVERIES:]

    try:
        _STORE.update(_mutate)
    except Exception:  # noqa: BLE001 — the log itself must never break delivery
        logger.warning("could not record notification delivery result", exc_info=True)
    if ok:
        logger.info("notification delivered via %s to %s", channel, target)
    else:
        logger.error("notification delivery failed via %s to %s: %s", channel, target, error)


# ── Channel senders (synchronous; called from the worker or a test) ─────────


def _connect_smtp(host: str, port: int, security: str) -> smtplib.SMTP:
    context = ssl.create_default_context()
    if security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT_S, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_S)
    server.ehlo()
    if security == "starttls":
        server.starttls(context=context)
        server.ehlo()
    return server


def _smtp_send(cfg: dict, subject: str, body: str) -> tuple[bool, str]:
    host = str(cfg.get("host") or "")
    try:
        port = int(cfg.get("port") or 25)
    except (TypeError, ValueError):
        return False, "SMTP port is not a number"
    security = str(cfg.get("security") or "starttls")
    username = str(cfg.get("username") or "")
    password = _decrypt(str(cfg.get("password") or ""))
    from_addr = str(cfg.get("from_addr") or "")
    recipients = [str(a) for a in (cfg.get("to_addrs") or []) if str(a).strip()]
    if not host or not from_addr or not recipients:
        return False, "SMTP is not configured (host/from/to)"

    message = EmailMessage()
    message["From"] = from_addr
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message.set_content(body)

    try:
        server = _connect_smtp(host, port, security)
        try:
            if username:
                server.login(username, password)
            server.send_message(message)
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001 — quit errors after a send are noise
                pass
    except Exception as exc:  # noqa: BLE001 — surfaced to the delivery log
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def _webhook_payload(cfg: dict, title: str, message: str, event: dict | None) -> dict:
    style = str(cfg.get("style") or "telegram")
    if style == "telegram":
        text = f"{title}\n{message}".strip()
        return {"chat_id": str(cfg.get("chat_id") or ""), "text": text[:4000]}
    if style == "discord":
        return {"content": f"**{title}**\n{message}"[:2000]}
    return {
        "title": title,
        "message": message,
        "source": (event or {}).get("source", ""),
        "kind": (event or {}).get("kind", "info"),
        "created_at": (event or {}).get("created_at", _now_iso()),
    }


def _webhook_send(cfg: dict, title: str, message: str, event: dict | None = None) -> tuple[bool, str]:
    url = str(cfg.get("url") or "")
    # Scheme allowlist: only http(s) reach urlopen, so a `file://` URL from a
    # corrupted store can never turn this into a local file read.
    if not url.startswith(("http://", "https://")):
        return False, "webhook URL is not configured"
    payload = json.dumps(_webhook_payload(cfg, title, message, event)).encode("utf-8")
    req = urlrequest.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=WEBHOOK_TIMEOUT_S) as resp:
            status = getattr(resp, "status", 200)
            if not 200 <= int(status) < 300:
                return False, f"webhook returned HTTP {status}"
    except Exception as exc:  # noqa: BLE001 — surfaced to the delivery log
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def _ntfy_send(cfg: dict, title: str, message: str, event: dict | None = None) -> tuple[bool, str]:
    topic = str(cfg.get("topic") or "").strip()
    if not topic:
        return False, "ntfy topic is not configured"
    # Quiet hours check
    start = str(cfg.get("quiet_hours_start") or "").strip()
    end = str(cfg.get("quiet_hours_end") or "").strip()
    if start and end:
        try:
            now = datetime.now(timezone.utc).strftime("%H:%M")
            # Simple HH:MM compare; no date roll-over handling for simplicity
            if start <= end:
                in_quiet = start <= now < end
            else:
                in_quiet = now >= start or now < end
            if in_quiet:
                return False, "quiet hours active"
        except Exception:
            pass  # ignore quiet hours parsing errors

    url = f"https://ntfy.sh/{topic}"
    # Prepare headers
    headers = {}
    token = str(cfg.get("token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    priority = str(cfg.get("priority") or "4").strip()
    if priority:
        headers["Priority"] = priority
    tags = str(cfg.get("tags") or "").strip()
    if tags:
        headers["Tags"] = tags
    # ntfy expects plain text or JSON; we send plain text with title in header
    if title:
        headers["Title"] = title[:256]
    body = message.encode("utf-8")
    req = urlrequest.Request(url, data=body, headers=headers, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=WEBHOOK_TIMEOUT_S) as resp:
            status = getattr(resp, "status", 200)
            if not 200 <= int(status) < 300:
                return False, f"ntfy returned HTTP {status}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def send_test(channel: str) -> dict:
    """Synchronously send a test message on one channel. Returns {ok, error}."""
    cfg = get_config()
    if channel == "smtp":
        ok, error = _smtp_send(
            cfg["smtp"], "EthOS test notification", "This is a test delivery from EthOS NAS — SMTP works."
        )
        _record("smtp", str(cfg["smtp"].get("host") or "?"), ok, error)
    elif channel == "webhook":
        ok, error = _webhook_send(
            cfg["webhook"], "EthOS test notification", "This is a test delivery from EthOS NAS.", None
        )
        _record("webhook", _mask_url(str(cfg["webhook"].get("url") or "")), ok, error)
    elif channel == "ntfy":
        ok, error = _ntfy_send(cfg["ntfy"], "EthOS test notification", "This is a test delivery from EthOS NAS — ntfy works.", None)
        _record("ntfy", str(cfg["ntfy"].get("topic") or "?"), ok, error)
    else:
        return {"ok": False, "error": f"unknown channel {channel!r}"}
    return {"ok": ok, "error": error}


# ── Dispatch (called from emit_event; never raises, never blocks) ───────────


def _should_forward(event: dict, cfg: dict) -> bool:
    if str(event.get("source") or "") in _NEVER_FORWARD:
        return False
    sources = cfg.get("sources") or []
    return str(event.get("source") or "") in sources


def dispatch(event: dict) -> None:
    """Queue an event for external delivery when routing matches. Never raises."""
    try:
        cfg = get_config()
        if not cfg["smtp"]["enabled"] and not cfg["webhook"]["enabled"] and not cfg["ntfy"]["enabled"]:
            return
        if not _should_forward(event, cfg):
            return
        try:
            _QUEUE.put_nowait(dict(event))
        except queue.Full:
            try:
                _QUEUE.get_nowait()  # drop the oldest — newest events matter more
            except queue.Empty:
                # Harmless race: the worker drained the queue between our Full
                # and this get; the put below then succeeds without a drop.
                pass
            _QUEUE.put_nowait(dict(event))
            logger.warning("notification delivery backlog full — dropped the oldest event")
        _ensure_worker()
    except Exception:  # noqa: BLE001 — delivery must never break emit_event
        logger.debug("notification delivery dispatch failed", exc_info=True)


def _ensure_worker() -> None:
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_worker_loop, name="notif-delivery", daemon=True)
        _WORKER.start()


def _worker_loop() -> None:
    while True:
        try:
            event = _QUEUE.get(timeout=1.0)
        except queue.Empty:
            continue
        except Exception:  # noqa: BLE001 — a broken queue must not kill the worker
            logger.error("notification delivery worker queue error", exc_info=True)
            continue
        try:
            cfg = get_config()
            title = str(event.get("title") or "Notification")
            message = str(event.get("message") or "")
            if cfg["smtp"]["enabled"] and _should_forward(event, cfg):
                ok, error = _smtp_send(
                    cfg["smtp"], f"[EthOS] {title}", f"{message}\n\n— EthOS NAS ({event.get('source', 'system')})"
                )
                _record("smtp", str(cfg["smtp"].get("host") or "?"), ok, error)
            if cfg["webhook"]["enabled"] and _should_forward(event, cfg):
                ok, error = _webhook_send(cfg["webhook"], title, message, event)
                _record("webhook", _mask_url(str(cfg["webhook"].get("url") or "")), ok, error)
            if cfg["ntfy"]["enabled"] and _should_forward(event, cfg):
                ok, error = _ntfy_send(cfg["ntfy"], title, message, event)
                _record("ntfy", str(cfg["ntfy"].get("topic") or "?"), ok, error)
        except Exception:  # noqa: BLE001 — one bad event must not stop the worker
            logger.error("notification delivery worker failed on an event", exc_info=True)
