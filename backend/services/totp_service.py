"""Per-user TOTP two-factor authentication (#188).

RFC 6238 TOTP implemented with the standard library only (``hmac``, ``struct``,
``secrets``, ``base64``) — no heavy feature dependencies in core requirements
(hard rule); the only extra is the tiny pure-python ``qrcode`` package used for
SVG rendering of the enrollment QR code.

State lives in ``users.json`` as a nested per-user object, written through the
locked/atomic store from :mod:`backend.services.users_store`::

    "totp": {
        "secret": "<base32>",            # active shared secret (enabled only)
        "pending_secret": "<base32>",    # enrollment not yet confirmed
        "enabled": true,
        "recovery": ["<sha256-hex>", ...],  # single-use hashes, consumed on use
        "created_at": "<iso>"
    }

Secret handling: the shared secret and the recovery codes are secrets — they
are never logged, never included in audit details and recovery codes are stored
only as SHA-256 hashes (the plaintext values are shown exactly once at
enrollment).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import logging
import secrets
import struct
import time
from datetime import datetime, timezone
from typing import Optional

from backend.services import users_store

logger = logging.getLogger("ethos-nas.services.totp_service")

#: RFC 6238 defaults used by EthOS.
STEP_SECONDS = 30
DIGITS = 6
#: Accept a code from one step in the past/future (clock drift, per RFC 6238 §5.2).
WINDOW_STEPS = 1
#: Number of single-use recovery codes generated at enrollment.
RECOVERY_COUNT = 8
#: otpauth:// issuer label shown in authenticator apps.
ISSUER = "EthOS NAS"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ── Secret + code primitives (pure functions) ────────────────────────────────


def generate_secret() -> str:
    """New random base32 shared secret (160-bit, RFC 4226 appendix A style)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _b32_decode(secret: str) -> bytes:
    padded = secret.upper().replace(" ", "") + "=" * (-len(secret) % 8)
    return base64.b32decode(padded)


def totp_at(secret: str, when: float, step: int = STEP_SECONDS, digits: int = DIGITS) -> str:
    """RFC 6238 TOTP value for a fixed unix timestamp (HMAC-SHA1)."""
    counter = int(when) // step
    digest = hmac.new(_b32_decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def totp_code(secret: str, when: Optional[float] = None) -> str:
    """Current TOTP code for *secret* (defaults to now)."""
    return totp_at(secret, time.time() if when is None else when)


def verify_code(secret: str, code: str, when: Optional[float] = None, window: int = WINDOW_STEPS) -> bool:
    """True when *code* matches the current (or ±*window* step) TOTP value.

    Constant-time comparison; malformed input simply does not match.
    """
    if not secret or not code:
        return False
    cleaned = "".join(ch for ch in str(code) if ch.isdigit())
    if len(cleaned) != DIGITS:
        return False
    now = time.time() if when is None else when
    for offset in range(-window, window + 1):
        candidate = totp_at(secret, now + offset * STEP_SECONDS)
        if hmac.compare_digest(candidate, cleaned):
            return True
    return False


def otpauth_uri(secret: str, username: str) -> str:
    """otpauth:// provisioning URI for authenticator apps."""
    from urllib.parse import quote

    label = quote(f"{ISSUER}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"


def qr_svg(uri: str) -> str:
    """Render an provisioning URI as a standalone SVG string (tiny dep: qrcode)."""
    import qrcode
    import qrcode.image.svg

    image = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=6, border=2)
    buf = io.BytesIO()
    image.save(buf)
    return buf.getvalue().decode("utf-8")


# ── Recovery codes (single-use, stored hashed) ───────────────────────────────


def _normalize_recovery(code: str) -> str:
    return "".join(ch for ch in str(code).lower() if ch.isalnum())


def hash_recovery(code: str) -> str:
    return hashlib.sha256(_normalize_recovery(code).encode()).hexdigest()


def generate_recovery_codes(count: int = RECOVERY_COUNT) -> tuple[list[str], list[str]]:
    """Return ``(plaintext_codes, sha256_hashes)`` — plaintext shown exactly once."""
    plaintext: list[str] = []
    for _ in range(count):
        raw = secrets.token_hex(5)  # 10 hex chars → grouped for readability
        plaintext.append(f"{raw[:5]}-{raw[5:]}")
    return plaintext, [hash_recovery(code) for code in plaintext]


# ── Store operations (users.json via users_store.update) ─────────────────────


def _cfg(user: dict) -> dict:
    cfg = user.get("totp")
    return cfg if isinstance(cfg, dict) else {}


def status(username: str) -> dict:
    """Public enrollment state — never the secret itself.

    Read-only (cached store): this runs on every password login, so it must
    never rewrite users.json.
    """
    user = next((u for u in users_store.load_cached() if u.get("username") == username), None)
    if user is None:
        return {"enabled": False, "recovery_remaining": 0}
    cfg = _cfg(user)
    recovery = cfg.get("recovery")
    remaining = len(recovery) if isinstance(recovery, list) else 0
    return {
        "enabled": bool(cfg.get("enabled")) and bool(cfg.get("secret")),
        "recovery_remaining": remaining,
    }


def begin_enrollment(username: str) -> Optional[dict]:
    """Create (or replace) the pending secret; returns provisioning material.

    The account is NOT enabled yet — :func:`confirm_enrollment` flips it once
    the user proves the authenticator works. Returns None for unknown users.
    """
    result: dict = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        secret = generate_secret()
        cfg = user.setdefault("totp", {})
        if not isinstance(cfg, dict):
            cfg = {}
            user["totp"] = cfg
        cfg["pending_secret"] = secret
        result["secret"] = secret

    users_store.update(_mutate)
    if not result:
        logger.warning("TOTP enrollment refused: unknown user %s", username)
        return None
    uri = otpauth_uri(result["secret"], username)
    # Log metadata only — never the secret (hard rule: no secrets in logs).
    logger.info("Started TOTP enrollment for user %s", username)
    return {"secret": result["secret"], "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


def confirm_enrollment(username: str, code: str) -> Optional[dict]:
    """Verify the first authenticator code; on success enable TOTP.

    Returns the fresh single-use recovery codes (plaintext, shown once) or None
    when the account is unknown / has no pending secret / the code is wrong.
    """
    result: dict = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        pending = str(cfg.get("pending_secret") or "")
        if not pending or not verify_code(pending, code):
            result["error"] = "invalid-code"
            return
        plaintext, hashes = generate_recovery_codes()
        user["totp"] = {
            "secret": pending,
            "enabled": True,
            "recovery": hashes,
            "created_at": _now(),
        }
        result["recovery_codes"] = plaintext

    users_store.update(_mutate)
    if result.get("error"):
        logger.warning("TOTP enrollment confirmation failed for %s: bad code", username)
        return None
    if not result:
        logger.warning("TOTP confirm refused: unknown user %s or no pending enrollment", username)
        return None
    logger.info("TOTP enabled for user %s (%d recovery codes issued)", username, len(result["recovery_codes"]))
    return {"recovery_codes": result["recovery_codes"]}


def disable(username: str) -> bool:
    """Remove all TOTP state (secret, pending secret, recovery hashes)."""
    removed = {"ok": False}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None or "totp" not in user:
            return
        del user["totp"]
        removed["ok"] = True

    users_store.update(_mutate)
    if removed["ok"]:
        logger.info("TOTP disabled for user %s", username)
    else:
        logger.warning("TOTP disable failed: unknown user %s or no TOTP state", username)
    return removed["ok"]


def check_login_factor(username: str, code: str) -> tuple[bool, str]:
    """Second factor at login. Returns ``(ok, how)`` with ``how`` in
    ``totp`` / ``recovery`` / ``none`` (no TOTP configured) / ``invalid``.

    A matching recovery code is consumed exactly once (single-use): the hash is
    removed from the store atomically before returning success.
    """
    users = users_store.load_cached()
    user = next((u for u in users if u.get("username") == username), None)
    if user is None:
        return False, "invalid"
    cfg = _cfg(user)
    secret = str(cfg.get("secret") or "")
    if not (cfg.get("enabled") and secret):
        return False, "none"

    cleaned = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(cleaned) == DIGITS and verify_code(secret, cleaned):
        return True, "totp"

    # Recovery code path — single use, consumed on success.
    candidate = _normalize_recovery(code or "")
    if candidate:
        target = hash_recovery(candidate)
        consumed = {"ok": False}

        def _mutate(users_list: list[dict]) -> None:
            acct = next((u for u in users_list if u.get("username") == username), None)
            if acct is None:
                return
            acct_cfg = _cfg(acct)
            hashes = acct_cfg.get("recovery")
            if not isinstance(hashes, list):
                return
            for entry in list(hashes):
                if isinstance(entry, str) and hmac.compare_digest(entry, target):
                    hashes.remove(entry)
                    consumed["ok"] = True
                    break

        users_store.update(_mutate)
        if consumed["ok"]:
            logger.info(
                "User %s logged in with a recovery code (%d left)", username, status(username)["recovery_remaining"]
            )
            return True, "recovery"

    return False, "invalid"


def rotate_recovery_codes(username: str) -> Optional[list[str]]:
    """Generate fresh recovery codes, replace stored hashes, and return plaintext codes.

    Logs an audit entry. Returns None if user has no enabled TOTP.
    """
    result = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        if not cfg.get("enabled") or not cfg.get("secret"):
            return
        plaintext, hashes = generate_recovery_codes()
        cfg["recovery"] = hashes
        cfg["created_at"] = _now()
        result["recovery_codes"] = plaintext

    users_store.update(_mutate)
    if not result:
        logger.warning("TOTP recovery rotation refused for %s: no enabled TOTP", username)
        return None
    logger.info("Rotated TOTP recovery codes for user %s", username)
    # audit log
    try:
        from backend.services import audit_service
        audit_service.record("totp_recovery_rotate", user=username, target="totp", detail="rotated")
    except Exception:
        logger.debug("Audit record for recovery rotation failed", exc_info=True)
    return result["recovery_codes"]
