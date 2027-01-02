"""EthOS NAS — Gallery private-section sub-router (PIN + at-rest encryption).

Extracted from `backend/routers/gallery.py` (#194, slice 3/3 of #22): the
private-section HTTP handlers and their request-bound glue live here so the
main gallery router stays thin. Included under the same `/api/gallery` prefix
via `gallery.router.include_router(router)` — the parent's path-scope
dependency applies to every route below. Pure code move — API responses are
unchanged.

Crypto, the encrypted-file format and the ps-token registry live in
services/gallery_private.py (TODO.md P2-02); this module keeps the
request-bound glue — JWT decoding, the PIN config lookup and the index lookup.

Private section security (PIN + at-rest encryption):
- POST /private-pin         — set a new PIN (first time) or change it;
                              both re-key all encrypted private files
- GET  /private-pin/status  — whether a PIN is configured
- POST /private-pin/verify  — check PIN, issue a short-lived Private
                              session token (ps_token)
- POST /private             — flag items private/public; making private
                              encrypts the file at rest, making public
                              decrypts and restores it
- GET  /private-media       — decrypted bytes of one private item
                              (session-gated; Range-capable via temp file)
- GET  /private-thumb       — on-the-fly WebP thumbnail (in-memory cache only)
- GET  /private-download    — the ENCRYPTED blob as an attachment, so a
                              downloaded copy of a private item is useless
"""

import asyncio
import hmac
import logging
import mimetypes
import os
import secrets
import sqlite3
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response  # pyright: ignore[reportMissingImports]
from fastapi.responses import FileResponse  # pyright: ignore[reportMissingImports]
from pydantic import BaseModel  # pyright: ignore[reportMissingImports]
from starlette.background import BackgroundTask  # pyright: ignore[reportMissingImports]

from cryptography.exceptions import InvalidTag  # pyright: ignore[reportMissingImports]

# JWT payload decoder (to bind Private sessions to the logged-in user)
from backend.routers.auth import _verify_token, require_admin
from backend.services import gallery_private, path_scope
from backend.services.gallery_index import (
    IMAGE_EXTS,
    VIDEO_EXTS,
    _db_path,
    _index_state,
    _load_config_from,
    _library,
)
from backend.services.gallery_private import ENC_SUFFIX

logger = logging.getLogger("ethos-nas.routers.gallery_private")

router = APIRouter()

PIN_MIN_LEN = gallery_private.PIN_MIN_LEN
SESSION_TTL = gallery_private.SESSION_TTL
_priv_sessions = gallery_private.SESSIONS
_priv_thumb_cache = gallery_private.THUMB_CACHE
_pin_hash = gallery_private.pin_hash
_enc_key = gallery_private.enc_key
_encrypt_file = gallery_private.encrypt_file
_decrypt_file = gallery_private.decrypt_file
_reencrypt_file = gallery_private.reencrypt_file
_issue_session = gallery_private.issue_session
_session_for = gallery_private.session_for
_decrypt_to_tmp = gallery_private.decrypt_to_tmp
_rm_quiet = gallery_private.rm_quiet
_private_image_thumb = gallery_private.private_image_thumb
_private_video_thumb = gallery_private.private_video_thumb

# PIN verification throttling (per user/IP)
_PIN_ATTEMPTS: dict[str, dict] = {}
PIN_MAX_ATTEMPTS = 5
PIN_BLOCK_SECONDS = 900  # 15 minutes


def _load_config() -> dict:
    return _load_config_from(_library().config_store)


def _save_config(config: dict) -> None:
    _library().config_store.save(config)


def _request_user(request: Request) -> str:
    """Username of the authenticated caller (JWT via header/cookie/query).

    The auth middleware already validated the token; this only re-decodes it.
    """
    token = None
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    else:
        for value in request.cookies.values():
            if isinstance(value, str) and value.startswith("eyJ"):
                token = value
                break
        if not token:
            token = (request.query_params.get("token") or "").strip()
    payload = _verify_token(token or "")
    return payload["username"] if payload else ""


def _request_user_strict(request: Request) -> str:
    """Username from Authorization header or cookie only (no query token).

    Used for private media endpoints where JWT must not leak via query string.
    Falls back to request.state.current_user for migration period when JWT is
    supplied via query param by the auth middleware.
    """
    token = None
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    else:
        token = request.cookies.get("ethos_token") or ""
        # Fallback: any JWT-looking cookie
        if not token:
            for value in request.cookies.values():
                if isinstance(value, str) and value.startswith("eyJ"):
                    token = value
                    break
    payload = _verify_token(token or "")
    username = payload["username"] if payload else ""
    if not username:
        # Migration fallback: auth middleware already validated JWT from query
        # and stored it in request.state.current_user. Use it to avoid breaking
        # clients during the transition without logging the token in URL.
        current = getattr(request.state, "current_user", None)
        if isinstance(current, dict):
            username = str(current.get("username") or "")
    return username


def _get_ps_token(request: Request) -> str:
    """Retrieve private session token from header or cookie (no query).

    Preferred header: X-Photos-Token. Cookie fallback: ps_token.
    Optional migration fallback to query param `ps` when ETHOS_GALLERY_PRIVATE_MIGRATION=1.
    """
    token = request.headers.get("X-Photos-Token")
    if token:
        return token.strip()
    token = request.cookies.get("ps_token")
    if token:
        return token.strip()
    # Migration fallback: allow query param during transition, but do not log it
    # in endpoint code. The flag is temporary and will be removed after frontend
    # migration completes.
    if os.getenv("ETHOS_GALLERY_PRIVATE_MIGRATION", "").lower() in ("1", "true", "yes"):
        token = request.query_params.get("ps")
        if token:
            return token.strip()
    return ""


def _resolve_priv_key(request: Request, pin: str, ps_token: str) -> tuple:
    """Get the AES key for a privacy operation.

    Accepts either an active Private session (ps token) or the PIN itself in
    the request body. Returns (key, error): error is '' | 'pin_not_set' |
    'no_session' | 'unauthenticated'.
    """
    user = _request_user(request)
    if not user:
        return None, "unauthenticated"
    sess = _session_for(ps_token, user)
    if sess is not None:
        return sess["key"], ""
    pin_cfg = _load_config().get("private_pin") or {}
    stored_hash = pin_cfg.get("hash", "")
    if pin and stored_hash:
        if hmac.compare_digest(_pin_hash(pin, pin_cfg["salt"]), stored_hash):
            return _enc_key(pin, pin_cfg["enc_salt"]), ""
    if not stored_hash:
        return None, "pin_not_set"
    return None, "no_session"


def _require_priv_session(request: Request) -> tuple[str, bytes]:
    ps_token = _get_ps_token(request)
    user = _request_user_strict(request)
    sess = _session_for(ps_token, user) if user else None
    if not sess:
        raise HTTPException(status_code=403, detail="pin_required")
    return user, sess["key"]


def _private_item_path(path: str) -> str:
    """Validate that `path` is an indexed private item; return its abs path."""
    ap = os.path.abspath(os.path.expanduser(path or ""))
    for it in _index_state["items"]:
        if it.get("private") and it["path"] == ap:
            return ap
    raise HTTPException(status_code=404, detail="Not a private item")


class GalleryPrivateRequest(BaseModel):
    paths: list[str] = []
    private: bool = True
    pin: str = ""  # the PIN itself (alternative to an active Private session)
    ps: str = ""  # Private session token from /private-pin/verify


def _apply_privacy_files(paths: list, make_private: bool, key: bytes) -> tuple:
    """Encrypt (make private) or decrypt+restore (make public) files in place.

    Runs in a worker thread.  Returns (done_paths, failed_entries).
    """
    done: list[str] = []
    failed: list[dict] = []
    for ap in paths:
        enc = ap + ENC_SUFFIX
        try:
            if make_private:
                if not os.path.isfile(enc):
                    _encrypt_file(ap, key)  # already encrypted → flag only
            elif os.path.isfile(enc):
                _decrypt_file(enc, key)  # legacy unencrypted private: nothing to do
        except Exception as exc:
            failed.append({"path": ap, "error": str(exc)})
            continue
        done.append(ap)
    return done, failed


@router.post("/private")
async def gallery_set_private(body: GalleryPrivateRequest, request: Request) -> dict:
    """Move items to/from the Private section.

    Making private encrypts each file at rest (<path>.ethos.enc); making public
    decrypts and restores the original.  Both need the AES key, supplied via an
    active Private session (``ps``) or the PIN itself (``pin``). Only regular
    media files inside a configured library folder are accepted; unknown paths
    come back in `failed` with an error.
    """
    cfg = _load_config()
    roots = [f["path"] for f in cfg.get("folders", [])]
    if not roots:
        raise HTTPException(status_code=400, detail="No library folders configured")
    allowed_exts = IMAGE_EXTS | VIDEO_EXTS
    wanted: set[str] = set()
    failed: list[dict] = []
    for p in body.paths[:500]:
        if not isinstance(p, str) or not p:
            continue
        ap = os.path.abspath(os.path.expanduser(p))
        if not any(ap == r or ap.startswith(r + os.sep) for r in roots):
            failed.append({"path": p, "error": "outside library"})
            continue
        ext = os.path.splitext(ap)[1].lower()
        if ext not in allowed_exts:
            failed.append({"path": p, "error": "not a media file"})
            continue
        wanted.add(ap)
    updated = 0
    indexed: set[str] = set()
    rows: dict[str, int] = {}
    if wanted:
        conn = sqlite3.connect(_db_path(), timeout=15.0)
        try:
            cur = conn.cursor()
            # One parameterized lookup per candidate (≤500, PK index) — no
            # dynamic IN-list interpolation; only indexed paths land in rows.
            for p in sorted(wanted):
                row = cur.execute("SELECT private FROM media WHERE path=?", (p,)).fetchone()
                if row is not None:
                    rows[p] = row[0]
        finally:
            conn.close()
    indexed = set(rows)

    # Do we actually need the key? (encrypting new files / decrypting existing ones)
    if body.private:
        need_key = any(os.path.isfile(p) and not os.path.isfile(p + ENC_SUFFIX) for p in indexed)
    else:
        need_key = any(rows[p] and os.path.isfile(p + ENC_SUFFIX) for p in indexed)

    key: Optional[bytes] = None
    if need_key:
        key, err = _resolve_priv_key(request, body.pin, body.ps)
        if key is None:
            status = 409 if err == "pin_not_set" else 403
            raise HTTPException(status_code=status, detail=err)

    done: list[str] = []
    if indexed:
        loop = asyncio.get_running_loop()
        done, ffailed = await loop.run_in_executor(
            None, _apply_privacy_files, sorted(indexed), body.private, key or b""
        )
        failed.extend(ffailed)

    if done:
        flag = 1 if body.private else 0
        conn = sqlite3.connect(_db_path(), timeout=15.0)
        try:
            cur = conn.cursor()
            for ap in sorted(done):
                cur.execute("UPDATE media SET private=? WHERE path=?", (flag, ap))
            conn.commit()
        finally:
            conn.close()
    failed.extend({"path": p, "error": "not indexed yet"} for p in sorted(wanted - indexed))

    flag = bool(body.private)
    done_set = set(done)
    for it in _index_state["items"]:
        if it["path"] in done_set:
            it["private"] = flag
    return {"ok": True, "updated": len(done), "failed": failed}


# ── Private PIN management + session-gated media endpoints ───────────────────


class PinSetRequest(BaseModel):
    action: str = "set"  # 'set' (first time) | 'change'
    new_pin: str = ""
    old_pin: str = ""


class PinVerifyRequest(BaseModel):
    pin: str = ""


@router.get("/private-pin/status")
async def gallery_private_pin_status() -> dict:
    """Whether a Private PIN is configured (drives create-vs-enter UI)."""
    cfg = _load_config()
    return {"set": bool((cfg.get("private_pin") or {}).get("hash"))}


@router.post("/private-pin/verify")
async def gallery_private_pin_verify(body: PinVerifyRequest, request: Request) -> dict:
    """Check the PIN and issue a short-lived Private session token.

    The token (ps_token) lives only in server memory for SESSION_TTL seconds
    and is bound to the logged-in user.  It unlocks view=private listings,
    private media/thumbnails, and privacy toggles without re-entering the PIN.
    """
    user = _request_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="unauthenticated")
    client_ip = request.client.host if request.client else "unknown"
    attempt_key = f"{user}:{client_ip}"
    now = time.time()
    entry = _PIN_ATTEMPTS.get(attempt_key)
    if entry:
        if entry["count"] >= PIN_MAX_ATTEMPTS and now - entry["first"] < PIN_BLOCK_SECONDS:
            raise HTTPException(status_code=429, detail="too many attempts")
        if now - entry["first"] >= PIN_BLOCK_SECONDS:
            entry["count"] = 0
            entry["first"] = now
    else:
        _PIN_ATTEMPTS[attempt_key] = {"count": 0, "first": now}
    pin_cfg = _load_config().get("private_pin") or {}
    if not pin_cfg.get("hash"):
        raise HTTPException(status_code=409, detail="pin_not_set")
    if not hmac.compare_digest(_pin_hash(body.pin, pin_cfg["salt"]), pin_cfg["hash"]):
        entry = _PIN_ATTEMPTS[attempt_key]
        entry["count"] += 1
        if entry["count"] >= PIN_MAX_ATTEMPTS:
            raise HTTPException(status_code=429, detail="too many attempts")
        raise HTTPException(status_code=403, detail="wrong_pin")
    # successful verification — reset attempts
    _PIN_ATTEMPTS.pop(attempt_key, None)
    key = _enc_key(body.pin, pin_cfg["enc_salt"])
    return {"ok": True, "ps_token": _issue_session(user, key)}


@router.post("/private-pin")
async def gallery_private_pin_set(body: PinSetRequest, request: Request, admin_user: dict = Depends(require_admin)) -> dict:
    """Set the Private PIN (first time) or change it.

    'set': stores PBKDF2 hash + encryption salt, then encrypts any items that
    were already flagged private but still sit on disk in plaintext.
    'change': verifies old_pin, re-encrypts every encrypted private file with a
    key derived from the new PIN (same enc_salt), then updates the stored hash.
    Both return a fresh ps_token so the UI can continue without another prompt.
    """
    user = admin_user.get("username")
    if not user:
        raise HTTPException(status_code=401, detail="unauthenticated")
    cfg = _load_config()
    pin_cfg = dict(cfg.get("private_pin") or {})

    if body.action == "set":
        if pin_cfg.get("hash"):
            raise HTTPException(status_code=409, detail="pin_already_set")
        if len(body.new_pin) < PIN_MIN_LEN:
            raise HTTPException(status_code=400, detail=f"PIN must be at least {PIN_MIN_LEN} characters")
        salt = secrets.token_hex(16)
        enc_salt = secrets.token_hex(16)
        key = _enc_key(body.new_pin, enc_salt)
        # Persist the PIN first so it survives a crash mid-migration.
        pin_cfg.update(salt=salt, hash=_pin_hash(body.new_pin, salt), enc_salt=enc_salt)
        cfg["private_pin"] = pin_cfg
        _save_config(cfg)
        migrated = 0
        failed_paths: list[str] = []
        for it in list(_index_state["items"]):
            if not it.get("private"):
                continue
            ap, enc = it["path"], it["path"] + ENC_SUFFIX
            try:
                if os.path.isfile(ap) and not os.path.isfile(enc):
                    await asyncio.to_thread(_encrypt_file, ap, key)
                    migrated += 1
            except Exception as exc:
                logger.warning("PIN set: migration failed for %s: %s", ap, exc)
                failed_paths.append(ap)
        if failed_paths:
            # A plaintext file must never stay flagged private (it would be
            # served unencrypted via /api/files/raw) — revert those flags.
            conn = sqlite3.connect(_db_path(), timeout=15.0)
            try:
                for ap in failed_paths:
                    conn.execute("UPDATE media SET private=0 WHERE path=?", (ap,))
                conn.commit()
            finally:
                conn.close()
            for it in _index_state["items"]:
                if it["path"] in set(failed_paths):
                    it["private"] = False
        return {"ok": True, "ps_token": _issue_session(user, key), "migrated": migrated, "failed": failed_paths}

    if body.action == "change":
        if not pin_cfg.get("hash"):
            raise HTTPException(status_code=409, detail="pin_not_set")
        if not hmac.compare_digest(_pin_hash(body.old_pin, pin_cfg["salt"]), pin_cfg["hash"]):
            raise HTTPException(status_code=403, detail="wrong_pin")
        if len(body.new_pin) < PIN_MIN_LEN:
            raise HTTPException(status_code=400, detail=f"PIN must be at least {PIN_MIN_LEN} characters")
        old_key = _enc_key(body.old_pin, pin_cfg["enc_salt"])
        new_key = _enc_key(body.new_pin, pin_cfg["enc_salt"])
        # Re-key every encrypted private file BEFORE updating the stored hash,
        # so a crash mid-way leaves the old PIN still valid and files intact.
        reencrypted = 0
        done_enc: list[str] = []
        failed_paths: list[str] = []
        for it in list(_index_state["items"]):
            if not it.get("private"):
                continue
            enc, ap = it["path"] + ENC_SUFFIX, it["path"]
            try:
                if os.path.isfile(enc):
                    await asyncio.to_thread(_reencrypt_file, enc, old_key, new_key)
                    done_enc.append(enc)
                    reencrypted += 1
            except Exception as exc:
                logger.warning("PIN change: re-encryption failed for %s: %s", ap, exc)
                failed_paths.append(ap)
        if failed_paths:
            # Roll the already re-keyed files back to the old key so the whole
            # set stays consistent with the (still stored) old PIN.
            for enc in done_enc:
                try:
                    await asyncio.to_thread(_reencrypt_file, enc, new_key, old_key)
                except Exception as exc:
                    logger.error("PIN change: rollback failed for %s: %s", enc, exc)
            # Aborting keeps the stored hash on the old PIN; any file that was
            # already re-keyed is recoverable with the new PIN only — refuse to
            # switch until every file has been converted.
            raise HTTPException(
                status_code=500,
                detail=f"re-encryption failed for {len(failed_paths)} file(s): "
                f"{', '.join(os.path.basename(p) for p in failed_paths[:3])}",
            )
        salt = secrets.token_hex(16)
        pin_cfg.update(salt=salt, hash=_pin_hash(body.new_pin, salt))
        cfg["private_pin"] = pin_cfg
        _save_config(cfg)
        # Old sessions still hold the old AES key — drop them all.
        _priv_sessions.clear()
        return {"ok": True, "ps_token": _issue_session(user, new_key), "reencrypted": reencrypted}

    raise HTTPException(status_code=400, detail="unknown action")


@router.get("/private-media")
async def gallery_private_media(request: Request, path: str = Query(...)):
    """Decrypted bytes of one private item (session-gated).

    Decrypts to a 0600 temp file so Range requests work for videos, then the
    temp file is deleted as soon as the response finishes.  No plaintext copy
    is ever persisted.
    """
    _user, key = _require_priv_session(request)
    ap = _private_item_path(path)
    enc = ap + ENC_SUFFIX
    if not os.path.isfile(enc):
        raise HTTPException(status_code=404, detail="Encrypted file missing")
    loop = asyncio.get_running_loop()
    try:
        tmp = await loop.run_in_executor(None, _decrypt_to_tmp, enc, key, ap)
    except (InvalidTag, ValueError) as exc:
        raise HTTPException(status_code=409, detail=f"decryption_failed: {exc}")
    media_type = mimetypes.guess_type(ap)[0] or "application/octet-stream"
    return FileResponse(tmp, media_type=media_type, background=BackgroundTask(_rm_quiet, tmp))


@router.get("/private-thumb")
async def gallery_private_thumb(
    request: Request, path: str = Query(...), size: int = Query(150, ge=32, le=640)
):
    """On-the-fly WebP thumbnail for a private item (session-gated).

    Cached in memory only — plaintext derivatives of private media are never
    written to disk.
    """
    _user, key = _require_priv_session(request)
    ap = _private_item_path(path)
    enc = ap + ENC_SUFFIX
    if not os.path.isfile(enc):
        raise HTTPException(status_code=404, detail="Encrypted file missing")
    try:
        st = os.stat(enc)
    except OSError:
        raise HTTPException(status_code=404, detail="Encrypted file missing") from None
    ck = (ap, size)
    hit = _priv_thumb_cache.get(ck)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return Response(content=hit[2], media_type="image/webp")

    loop = asyncio.get_running_loop()
    ext = os.path.splitext(ap)[1].lower()
    try:
        if ext in IMAGE_EXTS:
            webp: Optional[bytes] = await loop.run_in_executor(None, _private_image_thumb, enc, key, size)
        else:
            webp = await asyncio.wait_for(
                loop.run_in_executor(None, _private_video_thumb, enc, key, ap, size), timeout=90
            )
    except (InvalidTag, ValueError) as exc:
        raise HTTPException(status_code=409, detail=f"decryption_failed: {exc}")

    if webp is None:
        from backend.services.thumbnails import _video_fallback_svg

        return _video_fallback_svg(size)
    if len(_priv_thumb_cache) > 128:
        _priv_thumb_cache.pop(next(iter(_priv_thumb_cache)))  # evict oldest
    _priv_thumb_cache[ck] = (st.st_mtime, st.st_size, webp)
    return Response(content=webp, media_type="image/webp")


@router.get("/private-download")
async def gallery_private_download(request: Request, path: str = Query(...)):
    """Download a private item — serves the ENCRYPTED blob as an attachment.

    A copied/downloaded file is therefore useless without the PIN; in-app
    viewing (private-media) is the only way to see it decrypted.
    """
    _user, _key = _require_priv_session(request)
    ap = _private_item_path(path)
    enc = ap + ENC_SUFFIX
    if not os.path.isfile(enc):
        raise HTTPException(status_code=404, detail="Encrypted file missing")
    return FileResponse(enc, media_type="application/octet-stream", filename=os.path.basename(ap) + ENC_SUFFIX)
