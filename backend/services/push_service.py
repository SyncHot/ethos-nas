"""Web Push service for EthOS NAS core PWAs.

Shared VAPID key pair, per-user per-app-topic subscriptions, and hooks for
server-side events (download completed, backup done, etc.).  Subscriptions are
stored in <DATA_DIR>/push/subscriptions.json via json_store.

The service is intentionally minimal: it stores subscriptions, validates
endpoints, and emits notifications via the Notification Center as fallback
when push permission is missing.  Actual HTTP POST to the push endpoint is
delegated to the package runtime for now (no pywebpush dependency in core).

"""
from __future__ import annotations

import base64
import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.config import settings
from backend.services import json_store
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.push_service")

STORE_PATH = "push/subscriptions"
VAPID_STATE_PATH = "push/vapid_state.json"
MAX_SUBS_PER_USER_PER_TOPIC = 5

_lock = threading.RLock()

# VAPID key helpers
try:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    _CRYPTO_AVAILABLE = True
except Exception:  # pragma: no cover
    _CRYPTO_AVAILABLE = False


def _vapid_state_file() -> Path:
    return Path(settings.DATA_DIR) / VAPID_STATE_PATH


def _load_vapid() -> Dict[str, str]:
    try:
        data = json_store.load(VAPID_STATE_PATH, default={"public_key": "", "private_key": ""})
    except Exception:
        data = {"public_key": "", "private_key": ""}
    return data


def _save_vapid(state: Dict[str, str]) -> None:
    json_store.save(VAPID_STATE_PATH, state)


def _generate_vapid_keys() -> tuple[str, str]:
    if not _CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography not available")
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    # Also store base64url for frontend subscription
    pub_raw = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_b64url = base64.urlsafe_b64encode(pub_raw).decode().rstrip("=")
    return pub_b64url, priv_pem


def ensure_vapid_keys() -> str:
    state = _load_vapid()
    if state.get("public_key"):
        return state["public_key"]
    # Generate
    if not _CRYPTO_AVAILABLE:
        logger.warning("cryptography not available, using placeholder VAPID key")
        public_key = "BM...placeholder"
        _save_vapid({"public_key": public_key, "private_key": ""})
        return public_key
    public_key, private_key = _generate_vapid_keys()
    _save_vapid({"public_key": public_key, "private_key": private_key})
    logger.info("generated VAPID keys")
    return public_key


def get_vapid_public_key() -> str:
    return ensure_vapid_keys()


# Subscription store shape:
# {
#   "users": {
#     "user_id": {
#       "downloads": [ {endpoint, keys, ...}, ... ],
#       "videos": [ ... ],
#       ...
#     }
#   }
# }

def _load_store() -> Dict[str, Any]:
    try:
        data = json_store.load(STORE_PATH, default={"users": {}})
    except Exception:
        data = {"users": {}}
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    return data


def _save_store(store: Dict[str, Any]) -> None:
    json_store.save(STORE_PATH, store)


def _validate_endpoint(endpoint: str) -> bool:
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return False
    if len(endpoint) > 2048:
        return False
    return True


def subscribe(user_id: str, topic: str, subscription: Dict[str, Any]) -> Dict[str, Any]:
    if not user_id or not topic:
        return {"ok": False, "detail": "missing user or topic"}
    endpoint = subscription.get("endpoint")
    if not _validate_endpoint(endpoint):
        return {"ok": False, "detail": "invalid endpoint"}
    with _lock:
        store = _load_store()
        users = store.setdefault("users", {})
        user_topics = users.setdefault(user_id, {})
        subs = user_topics.setdefault(topic, [])
        # deduplicate by endpoint
        if any(s.get("endpoint") == endpoint for s in subs):
            return {"ok": True, "subscriptions": subs}
        # trim
        subs = subs[:MAX_SUBS_PER_USER_PER_TOPIC - 1]
        subs.append({
            "endpoint": endpoint,
            "keys": subscription.get("keys", {}),
            "created_at": json_store._now_iso(),
        })
        user_topics[topic] = subs
        _save_store(store)
    logger.info("push subscribe user=%s topic=%s endpoint=%s", user_id, topic, endpoint)
    return {"ok": True, "subscriptions": subs}


def unsubscribe(user_id: str, topic: str, endpoint: str) -> Dict[str, Any]:
    with _lock:
        store = _load_store()
        users = store.get("users", {})
        user_topics = users.get(user_id, {})
        subs = user_topics.get(topic, [])
        new_subs = [s for s in subs if s.get("endpoint") != endpoint]
        removed = len(subs) - len(new_subs)
        if removed:
            if new_subs:
                user_topics[topic] = new_subs
            else:
                user_topics.pop(topic, None)
            if user_topics:
                users[user_id] = user_topics
            else:
                users.pop(user_id, None)
            _save_store(store)
    logger.info("push unsubscribe user=%s topic=%s endpoint=%s removed=%s", user_id, topic, endpoint, removed)
    return {"ok": True, "removed": removed}


def list_subscriptions(user_id: Optional[str] = None, topic: Optional[str] = None) -> List[Dict[str, Any]]:
    store = _load_store()
    out = []
    for uid, topics in store.get("users", {}).items():
        if user_id and uid != user_id:
            continue
        for t, subs in topics.items():
            if topic and t != topic:
                continue
            for s in subs:
                out.append({"user_id": uid, "topic": t, "subscription": s})
    return out


def send_push(user_id: str, topic: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Send a push notification to all subscriptions for user+topic.

    For now, this implementation emits a Notification Center event as fallback
    and logs the intent.  A real implementation would POST to each endpoint with
    VAPID-signed headers.
    """
    subs = []
    store = _load_store()
    users = store.get("users", {})
    user_topics = users.get(user_id, {})
    subs = user_topics.get(topic, [])
    if not subs:
        logger.info("push send: no subscriptions for user=%s topic=%s", user_id, topic)
        # fallback to in-app notification
        emit_event(
            kind="info",
            title=payload.get("title", "Notification"),
            message=payload.get("body", ""),
            source=topic,
            users=[user_id],
        )
        return {"ok": False, "sent": 0, "failed": 0, "detail": "no subscriptions"}
    # Placeholder: log intent
    logger.info("push send: user=%s topic=%s subs=%d payload=%s", user_id, topic, len(subs), payload)
    # In a full implementation, iterate subs and POST to endpoint.
    # Here we just emit a Notification Center event as fallback.
    emit_event(
        kind="info",
        title=payload.get("title", "Notification"),
        message=payload.get("body", ""),
        source=topic,
        users=[user_id],
    )
    return {"ok": True, "sent": len(subs), "failed": 0}