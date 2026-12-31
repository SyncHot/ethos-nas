"""EthOS NAS — WebDAV share store + in-process DAV protocol core (#513).

Thin-core decision (parent ticket ``marcin/ethos-os-release#62``): the DAV
server is an **in-process subset of the protocol** implemented here — no new
apt packages, no pip dependency (``wsgidav`` rejected: heavy feature-only
dependency, thin-core rule), no external apache2/mod_dav (would force a
``system_requires`` install owned by another surface).

Supported methods: OPTIONS, PROPFIND (depth 0/1/infinity, capped walk),
GET/HEAD, PUT, DELETE, MKCOL, COPY, MOVE. LOCK/UNLOCK answer 501; anything
else 405.

Security model:
- Shares are enabled per name by an admin through ``/api/shares/webdav``;
  the target path passes ``path_scope.sanitize_share`` (only /home, /mnt and
  /media, never DATA_DIR) and must be an existing directory.
- Every DAV request path passes ``path_scope.sanitize_for`` as the
  authenticated Basic-auth identity, then a realpath containment check keeps
  the resolved path inside the share (traversal and symlink escape → 403).
- A missing/disabled share answers 404 — nothing leaks.
"""

import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from fastapi import HTTPException

from backend.config import settings
from backend.services import json_store, path_scope

logger = logging.getLogger("ethos-nas.services.webdav_service")

_STORE = json_store.get(settings.DATA_DIR / "webdav_shares.json", version=1)

# Same shape as SMB share names (shares_service._SHARE_NAME_RE) so a name is
# safe in a URL path and in smb.conf-style references.
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\-\.]{0,63}$")

# PROPFIND depth=infinity walk cap — a huge tree must not turn one request
# into an unbounded filesystem scan.
_MAX_PROPFIND_ENTRIES = 1000


class WebdavValidationError(RuntimeError):
    """Admin-facing validation failure (bad name/path) → 400/403/404."""

    def __init__(self, detail: str, status: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status = status


def _load() -> dict:
    data = _STORE.load()
    if not isinstance(data, dict) or not isinstance(data.get("shares"), dict):
        return {"shares": {}}
    return data


# ── store / admin API ────────────────────────────────────────────────────────


def list_shares() -> list[dict]:
    """All configured WebDAV shares, sorted by name."""
    shares = _load()["shares"]
    return [{"name": name, **{k: v for k, v in entry.items() if k != "name"}} for name, entry in sorted(shares.items())]


def get_enabled_share(name: str) -> Optional[dict]:
    """Return the share entry when it exists **and** is enabled, else None."""
    if not name or not _NAME_RE.match(name):
        return None
    entry = _load()["shares"].get(name)
    if not isinstance(entry, dict) or not entry.get("enabled", False):
        return None
    return {"name": name, **entry}


def enable_share(name: str, path: str) -> dict:
    """Enable (or re-point) a WebDAV share for an existing directory.

    ``path`` is validated by the caller's scope (``sanitize_share`` in the
    router); here we only require an existing directory and refuse DATA_DIR
    as a second line of defence.
    """
    if not _NAME_RE.match(name or ""):
        raise WebdavValidationError("Share name must be 1-64 chars of A-Z a-z 0-9 _ - .", 400)
    real = os.path.realpath(path)
    data_dir = os.path.realpath(str(settings.DATA_DIR))
    if real == data_dir or real.startswith(data_dir + os.sep):
        logger.warning("WebDAV share rejected inside the EthOS state directory: %s", name)
        raise WebdavValidationError("Access denied: the EthOS state directory cannot be shared", 403)
    if not os.path.isdir(real):
        raise WebdavValidationError("Share path must be an existing directory", 400)

    def _mutate(data) -> dict:
        # Mutate the loaded object **in place** — Store.update writes back the
        # object it loaded, not the mutator's return value.
        if not isinstance(data, dict):
            data = {}
        shares = data.get("shares")
        if not isinstance(shares, dict):
            shares = {}
            data["shares"] = shares
        shares[name] = {
            "path": real,
            "enabled": True,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        return data

    _STORE.update(_mutate)
    logger.info("WebDAV share '%s' enabled on %s", name, real)
    return {"name": name, "path": real, "enabled": True}


def disable_share(name: str) -> dict:
    """Remove a WebDAV share (idempotent)."""
    existed = name in _load()["shares"]

    def _mutate(data) -> dict:
        if isinstance(data, dict) and isinstance(data.get("shares"), dict):
            data["shares"].pop(name, None)
        return data

    _STORE.update(_mutate)
    if existed:
        logger.info("WebDAV share '%s' disabled", name)
    return {"name": name, "removed": existed}


# ── request-path resolution ──────────────────────────────────────────────────


def resolve_target(share_entry: dict, rel_path: str, username: str, role: str) -> str:
    """Resolve ``/dav/<share>/<rel_path>`` to a real absolute path.

    Runs the caller's own scope check (``path_scope.sanitize_for`` — admins
    keep full access, other accounts stay inside their home + /mnt + /media)
    and then enforces realpath containment inside the share, so ``..``
    segments and symlink hops cannot escape it. Raises 403/404 otherwise.
    """
    share_real = os.path.realpath(share_entry["path"])
    rel = (rel_path or "").strip("/")
    candidate = os.path.join(share_real, rel) if rel else share_real
    try:
        scoped = path_scope.sanitize_for(candidate, username, role)
    except HTTPException as exc:
        logger.warning("WebDAV scope denial for user %r on %s", username, candidate)
        raise
    real = os.path.realpath(scoped)
    if real != share_real and not real.startswith(share_real + os.sep):
        logger.warning(
            "WebDAV path escape attempt by user %r: %s -> %s (share %s)",
            username,
            candidate,
            real,
            share_entry.get("name"),
        )
        raise HTTPException(status_code=403, detail="Access denied")
    return real


# ── DAV protocol core ────────────────────────────────────────────────────────


def walk(real_root: str, depth: int) -> list[dict]:
    """List ``real_root`` (and children for depth>=1) as entry dicts.

    Entries carry ``rel`` (POSIX path relative to the share root, "" for the
    root itself), ``is_dir``, ``size``, ``mtime`` (RFC 1123) and ``name``.
    The walk is capped at ``_MAX_PROPFIND_ENTRIES``.
    """
    from email.utils import formatdate

    entries: list[dict] = []

    def _entry(path: str, rel: str) -> Optional[dict]:
        try:
            st = os.stat(path)
        except OSError:
            logger.error("WebDAV PROPFIND cannot stat %s", path, exc_info=True)
            return None
        return {
            "rel": rel,
            "is_dir": os.path.isdir(path),
            "size": st.st_size,
            "mtime": formatdate(st.st_mtime, usegmt=True),
            "name": os.path.basename(path) or "/",
        }

    root_entry = _entry(real_root, "")
    if root_entry is None:
        return entries
    entries.append(root_entry)
    if depth <= 0 or not os.path.isdir(real_root):
        return entries
    if depth == 1:
        try:
            names = sorted(os.listdir(real_root))
        except OSError:
            logger.error("WebDAV PROPFIND cannot list %s", real_root, exc_info=True)
            return entries
        for name in names[:_MAX_PROPFIND_ENTRIES]:
            if len(entries) >= _MAX_PROPFIND_ENTRIES:
                break
            child = os.path.join(real_root, name)
            entry = _entry(child, rel_of(real_root, child))
            if entry is not None:
                entries.append(entry)
        return entries
    # depth = infinity — bounded recursive walk
    stack = [real_root]
    while stack and len(entries) < _MAX_PROPFIND_ENTRIES:
        current = stack.pop()
        try:
            names = sorted(os.listdir(current))
        except OSError:
            continue
        for name in names:
            if len(entries) >= _MAX_PROPFIND_ENTRIES:
                break
            child = os.path.join(current, name)
            entry = _entry(child, rel_of(real_root, child))
            if entry is None:
                continue
            entries.append(entry)
            if entry["is_dir"]:
                stack.append(child)
    return entries


def rel_of(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def propfind_xml(share_name: str, real_root: str, depth: int) -> bytes:
    """Render a DAV:multistatus response for PROPFIND (values XML-escaped)."""
    parts = [
        '<?xml version="1.0" encoding="utf-8" ?>',
        '<d:multistatus xmlns:d="DAV:">',
    ]
    for entry in walk(real_root, depth):
        href = "/dav/" + quote(share_name)
        if entry["rel"]:
            href += "/" + "/".join(quote(seg) for seg in entry["rel"].split("/"))
        href = xml_escape(href)
        resourcetype = "<d:collection/>" if entry["is_dir"] else ""
        props = [f"<d:resourcetype>{resourcetype}</d:resourcetype>"]
        if not entry["is_dir"]:
            props.append(f"<d:getcontentlength>{entry['size']}</d:getcontentlength>")
            ctype = _content_type(entry["name"])
            if ctype:
                props.append(f"<d:getcontenttype>{xml_escape(ctype)}</d:getcontenttype>")
        props.append(f"<d:getlastmodified>{xml_escape(entry['mtime'])}</d:getlastmodified>")
        parts.append("<d:response>")
        parts.append(f"<d:href>{href}</d:href>")
        parts.append("<d:propstat><d:prop>")
        parts.extend(props)
        parts.append("</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>")
        parts.append("</d:response>")
    parts.append("</d:multistatus>")
    return "".join(parts).encode("utf-8")


def _content_type(name: str) -> Optional[str]:
    import mimetypes

    ctype, _ = mimetypes.guess_type(name)
    return ctype


# ── filesystem operations (paths already resolved + scope-checked) ──────────


def write_file(real_path: str, data: bytes) -> bool:
    """Write ``data`` to ``real_path``, creating parent directories.

    Returns True when the file did not exist before.
    """
    existed = os.path.exists(real_path)
    parent = os.path.dirname(real_path)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            logger.error("WebDAV PUT cannot create parents for %s", real_path, exc_info=True)
            raise HTTPException(status_code=409, detail="Conflict: parent path unavailable")
    try:
        with open(real_path, "wb") as fh:
            fh.write(data)
    except OSError:
        logger.error("WebDAV PUT failed for %s", real_path, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to write file")
    return not existed


def delete_path(real_path: str) -> None:
    """Delete a file or an **empty** directory; non-empty dir → 409."""
    if os.path.isdir(real_path):
        try:
            os.rmdir(real_path)
            return
        except OSError:
            raise HTTPException(status_code=409, detail="Conflict: directory is not empty")
    try:
        os.unlink(real_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Not found")
    except OSError:
        logger.error("WebDAV DELETE failed for %s", real_path, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete")


def make_collection(real_path: str) -> None:
    """MKCOL: create a directory; parents must exist (RFC 4918)."""
    if os.path.exists(real_path):
        raise HTTPException(status_code=405, detail="Method not allowed: resource exists")
    parent = os.path.dirname(real_path)
    if parent and not os.path.isdir(parent):
        raise HTTPException(status_code=409, detail="Conflict: parent collection does not exist")
    try:
        os.mkdir(real_path)
    except OSError:
        logger.error("WebDAV MKCOL failed for %s", real_path, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create collection")


def copy_or_move(src: str, dst: str, move: bool) -> None:
    """COPY/MOVE a file or directory tree within the already-checked scope."""
    if not os.path.exists(src):
        raise HTTPException(status_code=404, detail="Not found")
    if os.path.commonpath([src, dst]) == src and move:
        # Moving a collection into itself — refuse (RFC allows 409 here).
        raise HTTPException(status_code=409, detail="Conflict: cannot move a resource into itself")
    if os.path.isdir(dst):
        # Merge into an existing collection; files are overwritten.
        target = os.path.join(dst, os.path.basename(src))
    else:
        target = dst
    try:
        if os.path.isdir(src):
            if move:
                shutil.move(src, target)
            else:
                shutil.copytree(src, target, dirs_exist_ok=True)
        else:
            parent = os.path.dirname(target)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            if move:
                shutil.move(src, target)
            else:
                shutil.copy2(src, target)
    except HTTPException:
        raise
    except OSError:
        logger.error("WebDAV COPY/MOVE failed %s -> %s", src, target, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to copy/move")
