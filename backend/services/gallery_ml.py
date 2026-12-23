"""EthOS NAS — Gallery Photos-ML service (faces / tags / sharpness / meta).

Extracted from `backend/routers/gallery.py` (#194, slice 3/3 of #22) so the
Photos ML engine domain follows the repo rule "new logic lives in
backend/services/" and the router keeps only endpoints + thin delegation.
Pure code move — API responses are unchanged.

What lives here:
- Faces (#157): cluster visibility filter (private/encrypted/out-of-scope
  members never exposed), thumbnail URLs, GET /faces merge with persisted
  names and POST /faces/name resolution — all through photos_ml_service over
  loopback, degrading gracefully when the engine is absent.
- Tags (#159): per-user tags.json cache-first proxy for GET /tags; content
  key (size:mtime) invalidation.
- Sharpness pass (#177): the background worker scoring unscored library
  photos through the engine and persisting scores in the index, plus its
  progress state and the start/report entry point.
- Explicit ML scan + status (#405): `start_ml_scan` feeds every visible
  library image to the engine's face scan on demand (rescan no longer feeds —
  engines installed after a rescan would never see the library otherwise) and
  `ml_status` reports engine/faces/sharpness/analysis progress.
- Per-file metadata: on-demand EXIF reading for the details panel (`read_meta`).

Privacy mirrors everywhere: private-flagged and .ethos.enc items are never
sent to the engine nor exposed; out-of-scope paths are rejected by path_scope.
"""

import asyncio
import logging
import mimetypes
import os
from typing import List, Optional
from urllib.parse import quote

from fastapi import HTTPException
from PIL import Image

from backend.services import package_client, path_scope, photos_ml_service, user_data
from backend.services.gallery_index import (
    _INDEX_LOCK,
    _db_connect,
    _ensure_fresh_index,
    _gps_decimal,
    _index_state,
    _library,
    _load_library_index,
)
from backend.services.gallery_private import ENC_SUFFIX

logger = logging.getLogger("ethos-nas.services.gallery_ml")


# ── Faces — Photos ML engine loopback + per-user name store (#157) ─────────
# The engine (ethos-photos-ml, runtime: venv) clusters faces over explicit
# paths; the core fetches its clusters over loopback, filters every member
# through the caller's scope BEFORE anything is returned or persisted (private
# and .ethos.enc items are never exposed — hard rule), merges user-given names
# from faces.json (content-based matching: engine cluster ids are positional
# per scan) and degrades gracefully when the engine is not installed/running.


def _faces_visible(members: List[str]) -> List[str]:
    """Cluster members the caller may see: in scope, not encrypted, not private."""
    items = _index_state["items"] or []
    private_paths = {it.get("path") for it in items if it.get("private")}
    out = []
    for path in members:
        if not path or path.endswith(ENC_SUFFIX) or path in private_paths:
            continue
        try:
            path_scope.sanitize(path)
        except HTTPException:
            continue
        out.append(path)
    return out


def _faces_thumb(path: str, items_by_path: dict) -> str:
    """Thumbnail URL for a member, cache-busted by index mtime (same as /geo)."""
    modified = int((items_by_path.get(path) or {}).get("modified") or 0)
    return f"/api/files/thumbnail?path={quote(path, safe='')}&size=150&v={modified}"


async def faces_response() -> dict:
    """Face clusters for the caller's library, merged with persisted names.

    Returns {engine:{available}, clusters:[{id,name,named,representative,size,
    faces,members,thumb}]} — biggest clusters first. Private/encrypted/out-of-
    scope members are filtered out (a cluster whose members are all filtered is
    skipped entirely); when the engine package is not installed or not running
    the response degrades to {"engine":{"available":false},"clusters":[]}.
    """
    _ensure_fresh_index()
    username = user_data.current_username()
    try:
        clusters = await asyncio.to_thread(photos_ml_service.fetch_clusters)
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        # Graceful degradation: the Photos app shows no faces, nothing crashes.
        logger.error("Photos ML engine unavailable — returning no faces: %s", exc, exc_info=True)
        return {"engine": {"available": False}, "clusters": []}
    named = await asyncio.to_thread(photos_ml_service.load_named, username)
    items_by_path = {it.get("path"): it for it in (_index_state["items"] or [])}
    out = []
    for cluster in clusters:
        members = _faces_visible(cluster["members"])
        if not members:
            continue  # every member private/out-of-scope — never expose the cluster
        representative = cluster["representative"] if cluster["representative"] in members else members[0]
        match = photos_ml_service.match_name(members, named)
        out.append(
            {
                "id": cluster["id"],
                "name": (match or {}).get("name", ""),
                "named": bool(match),
                "representative": representative,
                "size": len(members),
                "faces": cluster["faces"],
                "members": members,
                "thumb": _faces_thumb(representative, items_by_path),
            }
        )
    out.sort(key=lambda c: (-c["size"], str(c["representative"])))
    return {"engine": {"available": True}, "clusters": out}


async def set_cluster_name(cluster_id: int, name: str) -> dict:
    """Name/rename a face cluster; an empty `name` removes the name.

    The cluster is resolved server-side from the engine's current clusters (the
    client never supplies member paths), only visible members are persisted, and
    the name survives rescans/restarts via per-user faces.json. 503 when the
    engine is unreachable, 404 for an unknown or fully-private cluster.
    """
    _ensure_fresh_index()
    username = user_data.current_username()
    try:
        clusters = await asyncio.to_thread(photos_ml_service.fetch_clusters)
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        logger.error("Photos ML engine unavailable for naming: %s", exc, exc_info=True)
        raise HTTPException(status_code=503, detail="engine_unavailable") from None
    cluster = next((c for c in clusters if c.get("id") == cluster_id), None)
    if cluster is None:
        raise HTTPException(status_code=404, detail="unknown_cluster")
    members = _faces_visible(cluster["members"])
    if not members:
        # Fully private/out-of-scope: behave as unknown rather than leak existence.
        raise HTTPException(status_code=404, detail="cluster_not_visible")
    name = (name or "").strip()[: photos_ml_service.NAME_MAX_LEN]
    if not name:
        removed = await asyncio.to_thread(photos_ml_service.clear_name, username, members)
        return {"ok": True, "name": "", "removed": removed}
    representative = cluster["representative"] if cluster["representative"] in members else members[0]
    entry = await asyncio.to_thread(photos_ml_service.upsert_name, username, name, members, representative)
    return {"ok": True, "cluster_id": cluster_id, "name": entry["name"]}


# ── Tags — Photos ML engine /tags proxy + per-user tags.json cache (#159) ────
# The engine computes suggested tags (mobilenetv2 / imagenet-1k) for one photo
# and caches them by content key; the core adds a per-user cache so the `?tag=`
# filter on /items works without querying the engine per item. Privacy mirrors
# /faces: private-flagged and .ethos.enc items are never exposed, out-of-scope
# paths are rejected by path_scope, and the engine only ever sees explicit
# paths that already passed both gates.


def _file_key(abs_path: str) -> str:
    """Content fingerprint (size:mtime) stamping a cached tag entry."""
    try:
        st = os.stat(abs_path)
    except OSError:
        return ""
    return f"{st.st_size}:{int(st.st_mtime)}"


async def tag_suggestions(path: str) -> dict:
    """AI tag suggestions for one photo — cache-first, engine on miss.

    Returns {path, tags, cached, computed_at}. The per-user tags.json store
    answers when its content key still matches the file; a miss (or a changed
    file) proxies the engine over loopback and persists the result. Private-
    flagged and .ethos.enc items are never exposed (404 — same rule as /faces);
    out-of-scope paths are rejected by path_scope. 503 engine_unavailable when
    the engine is unreachable and nothing valid is cached.
    """
    username = user_data.current_username()
    abs_path = os.path.abspath(os.path.expanduser(path or ""))
    if not abs_path or abs_path.endswith(ENC_SUFFIX):
        raise HTTPException(status_code=404, detail="not_found")
    private_paths = {it.get("path") for it in (_index_state["items"] or []) if it.get("private")}
    if abs_path in private_paths:
        raise HTTPException(status_code=404, detail="not_found")
    try:
        path_scope.sanitize(abs_path)
    except HTTPException:
        raise HTTPException(status_code=404, detail="not_found") from None

    key = _file_key(abs_path)
    cached = (await asyncio.to_thread(photos_ml_service.load_tag_cache, username)).get(abs_path)
    if cached and cached.get("tags") and (not key or cached.get("key") == key):
        return {"path": abs_path, "tags": cached["tags"], "cached": True, "computed_at": cached.get("computed_at")}

    try:
        result = await asyncio.to_thread(photos_ml_service.fetch_tags, abs_path)
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        # Graceful degradation: the Photos app hides the tag chips, nothing crashes.
        logger.error("Photos ML engine unavailable for tags: %s", exc, exc_info=True)
        raise HTTPException(status_code=503, detail="engine_unavailable") from None
    await asyncio.to_thread(
        photos_ml_service.cache_tags, username, abs_path, result["tags"], result["computed_at"], key
    )
    return {"path": abs_path, "tags": result["tags"], "cached": result["cached"], "computed_at": result["computed_at"]}


# ── Sharpness analysis pass (Photos ML engine /sharpness) — #177 ────────────
# On-demand background worker that scores unscored library photos through the
# ethos-photos-ml engine and persists the numeric score in the index (feeds
# /items?blurry=1). Privacy mirrors /faces and /tags: private-flagged and
# .ethos.enc items are never sent to the engine. Progress lives in lib.state
# and is exposed through /rescan-status; the Photos UI drives core/progress.js
# from it (ethos-packages child ticket).


def sharpness_state(lib) -> dict:
    """Progress dict of the sharpness pass (created lazily for old states)."""
    prog = lib.state.get("sharpness_progress")
    if not isinstance(prog, dict):
        prog = {"total": 0, "done": 0, "errors": 0}
        lib.state["sharpness_progress"] = prog
    return prog


# Backwards-compatible private alias (router anchors used _sharpness_state).
_sharpness_state = sharpness_state


def _visible_image_paths(username: str, role: str) -> List[str]:
    """Library image paths the owner may actually see (#405 shared filter).

    One visibility gate for every engine-facing worker: private-flagged items,
    .ethos.enc artefacts and anything outside the owner's path scope are
    dropped BEFORE any loopback call (hard rule: the engine never learns a
    private or out-of-scope path). Used by both the explicit scan feed and the
    sharpness pass.
    """
    lib = _library(username)
    conn = _db_connect(lib.db_path)
    try:
        rows = conn.execute("SELECT path FROM media WHERE type='image' AND private=0").fetchall()
    finally:
        conn.close()
    visible: List[str] = []
    for (path,) in rows:
        if not path or path.endswith(ENC_SUFFIX):
            continue
        try:
            path_scope.sanitize_for(path, username, role)
        except HTTPException:
            continue  # out of the owner's scope — never offered to the engine
        visible.append(path)
    return visible


async def run_sharpness_scan(username: str, role: str = "user") -> None:
    """Score one library's unscored images through the ML engine (#177).

    Background task (task_registry.spawn) under system scope — the worker only
    sends indexed paths to the loopback engine and writes the account's own
    SQLite index; it never walks the filesystem. Engine absence aborts the
    pass gracefully (logged, no crash); per-photo call errors are logged and
    skipped so one bad file cannot stall the whole library.
    """
    lib = _library(username)
    async with _INDEX_LOCK:
        if lib.state.get("sharpness_scanning"):
            return  # a pass is already in flight (double-spawn guard)
        lib.state["sharpness_scanning"] = True
        sharpness_state(lib).update({"total": 0, "done": 0, "errors": 0})
    conn = _db_connect(lib.db_path)
    try:
        # Shared visibility filter (#405): private/encrypted/out-of-scope rows
        # are dropped here exactly like in the explicit scan feed.
        targets = _visible_image_paths(username, role)
        prog = sharpness_state(lib)
        prog.update({"total": len(targets), "done": 0, "errors": 0})
        aborted = False
        with path_scope.system_scope():
            for path in targets:
                try:
                    result = await asyncio.to_thread(photos_ml_service.fetch_sharpness, path)
                except package_client.PackageUnavailable as exc:
                    # Engine down/absent — aborting beats hammering it per photo.
                    logger.error("Photos ML engine unavailable for sharpness pass: %s", exc, exc_info=True)
                    aborted = True
                    break
                except package_client.PackageCallError as exc:
                    logger.error("Sharpness scoring failed for %s: %s", path, exc, exc_info=True)
                    prog["errors"] += 1
                    continue
                # fetch_sharpness validates the score is a float before returning.
                conn.execute("UPDATE media SET sharpness=? WHERE path=?", (result["sharpness"], path))
                conn.commit()
                prog["done"] += 1
        if not aborted:
            # Refresh the in-memory index so /items serves the new scores
            # without waiting for the next rescan.
            _load_library_index(lib)
        logger.info(
            "Sharpness pass finished for %s: %d scored, %d errors%s",
            username,
            prog["done"],
            prog["errors"],
            " (engine unavailable — aborted)" if aborted else "",
        )
    except Exception as exc:  # noqa: BLE001 — a background worker must never die silently
        logger.error("Sharpness pass failed for %s: %s", username, exc, exc_info=True)
    finally:
        conn.close()
        lib.state["sharpness_scanning"] = False


async def start_sharpness_scan(username: str, spawn, role: str = "user") -> dict:
    """Start (or report) the background sharpness analysis pass (#177).

    `spawn` is the task_registry.spawn callable (injected to keep this service
    free of scheduler wiring in tests). Idempotent: a second call while a pass
    runs reports the existing one. Returns the /sharpness-scan response body.
    """
    lib = _library(username)
    async with _INDEX_LOCK:
        if lib.state.get("sharpness_scanning"):
            return {"ok": True, "accepted": False, "running": True}
        spawn(run_sharpness_scan(username, role), name="gallery-sharpness-scan")
    return {"ok": True, "accepted": True, "running": True}


# ── Explicit Photos-ML scan + status (#405) — POST /ml/scan, GET /ml/status ──
# The post-rescan feed of #381 was removed: an engine installed AFTER the last
# rescan never saw the library (Faces/Blurred stayed empty forever). Analysis
# is now an explicit, idempotent action — the Photos UI (or an operator) calls
# POST /api/gallery/ml/scan, which feeds every visible image and starts the
# sharpness pass; GET /api/gallery/ml/status reports progress.


async def start_ml_scan(username: str, role: str, spawn) -> dict:
    """Explicitly feed the library's visible photos to the engine (#405).

    The sharpness pass starts FIRST so it runs regardless of the face-feed
    outcome. Then every visible image (private/encrypted/out-of-scope dropped
    by :func:`_visible_image_paths`) is pushed to the engine's face scan in
    PHOTOS_ML_MAX_PATHS chunks. 503 ``engine_unavailable`` when the engine is
    not installed/running, 409 ``scan_busy`` when a scan is already running;
    an empty or fully-private library is a successful no-op (fed=0).
    """
    sharpness = await start_sharpness_scan(username, spawn, role=role)
    try:
        status = await asyncio.to_thread(photos_ml_service.fetch_status)
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        logger.error("Photos ML engine unavailable for explicit scan: %s", exc, exc_info=True)
        raise HTTPException(status_code=503, detail="engine_unavailable") from None
    if status.get("state") == "scanning":
        raise HTTPException(status_code=409, detail="scan_busy")
    visible = _visible_image_paths(username, role)
    fed = 0
    accepted = 0
    if not visible:
        logger.info("No visible photos to feed the Photos ML engine for %s", username)
    else:
        chunk_size = photos_ml_service.PHOTOS_ML_MAX_PATHS
        with path_scope.system_scope():
            for start in range(0, len(visible), chunk_size):
                chunk = visible[start : start + chunk_size]
                try:
                    accepted += await asyncio.to_thread(photos_ml_service.push_scan, chunk)
                except package_client.PackageUnavailable as exc:
                    logger.error("Photos ML engine unavailable during scan feed: %s", exc, exc_info=True)
                    raise HTTPException(status_code=503, detail="engine_unavailable") from None
                except package_client.PackageCallError as exc:
                    if getattr(exc, "code", None) == 409:
                        # Engine went busy between the status check and the push.
                        raise HTTPException(status_code=409, detail="scan_busy") from None
                    # Any other engine error — degrade, keep what was fed.
                    logger.warning("Photos ML scan feed stopped for %s: %s", username, exc)
                    break
                fed += len(chunk)
    if fed:
        logger.info("Fed %d photo paths to the Photos ML engine for %s (%d accepted)", fed, username, accepted)
    return {"ok": True, "engine": {"available": True}, "fed": fed, "accepted": accepted, "sharpness": sharpness}


async def ml_status() -> dict:
    """Photos-ML progress snapshot for the caller (#405 — GET /ml/status).

    Returns ``{engine:{available,state,...}, faces:{state,processed,total},
    sharpness:{scanning,total,done,errors}, analysis:{images,scored,unscored,
    needs_analysis}}``. Degrades to ``engine.available=false`` when the engine
    package is absent; the index counters stay accurate either way.
    """
    _ensure_fresh_index()
    username = user_data.current_username()
    lib = _library(username)
    try:
        engine = await asyncio.to_thread(photos_ml_service.fetch_status)
        available = True
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        logger.error("Photos ML engine status unavailable: %s", exc, exc_info=True)
        engine = {}
        available = False
    prog = sharpness_state(lib)
    conn = _db_connect(lib.db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(sharpness IS NOT NULL), 0) FROM media"
            " WHERE type='image' AND private=0 AND path NOT LIKE ?",
            (f"%{ENC_SUFFIX}",),
        ).fetchone()
    finally:
        conn.close()
    images = int(row[0] or 0)
    scored = int(row[1] or 0)
    unscored = max(images - scored, 0)
    engine_total = int(engine.get("total") or 0)
    engine_processed = int(engine.get("processed") or 0)
    return {
        "engine": {
            "available": available,
            "state": engine.get("state", ""),
            "processed": engine_processed,
            "total": engine_total,
            "images": int(engine.get("images") or 0),
            "tagged_images": int(engine.get("tagged_images") or 0),
            "last_run_at": float(engine.get("last_run_at") or 0.0),
            "last_error": engine.get("last_error", ""),
        },
        # Face-clustering progress = the engine's scan job (state/processed/total).
        "faces": {
            "state": engine.get("state", "") if available else "unavailable",
            "processed": engine_processed if available else 0,
            "total": engine_total if available else 0,
        },
        "sharpness": {
            "scanning": bool(lib.state.get("sharpness_scanning")),
            "total": int(prog.get("total") or 0),
            "done": int(prog.get("done") or 0),
            "errors": int(prog.get("errors") or 0),
        },
        "analysis": {
            "images": images,
            "scored": scored,
            "unscored": unscored,
            "needs_analysis": bool(unscored > 0) or (available and engine_total > engine_processed),
        },
    }


# ── Per-file metadata (EXIF) — on demand, not indexed ───────────────────────


def read_meta(src: str, orig: str) -> dict:
    """File + EXIF metadata for one media file (best-effort; never raises).

    `src` is the readable file (decrypted temp for private items), `orig` the
    on-disk path used for size/date and MIME detection.
    """
    meta: dict = {"path": orig}
    try:
        st = os.stat(orig) if os.path.exists(orig) else os.stat(src)
        meta["size"] = int(st.st_size)
        meta["mtime"] = int(st.st_mtime)
    except OSError:
        pass  # probe failure means 'not present'
    mime = mimetypes.guess_type(orig)[0] or ""
    if not mime.startswith("image/"):
        return meta  # videos: basic file info only
    try:
        with Image.open(src) as img:
            w, h = img.size
            exif = img.getexif()
            meta["width"] = int(w)
            meta["height"] = int(h)

            def s(tag):
                v = exif.get(tag)
                return str(v).strip() if v is not None else None

            try:
                eifd = exif.get_ifd(0x8769)  # ExifIFD
            except Exception:
                eifd = None

            def es(tag):
                if eifd is None:
                    return None
                v = eifd.get(tag)
                return str(v).strip() if v is not None else None

            def num(tag, where=0):
                try:
                    src_ifd = exif if where == 0 else eifd
                    if src_ifd is None:
                        return None
                    v = src_ifd.get(tag)
                    return float(v) if v is not None else None
                except Exception:
                    return None

            make, model, software = s(0x010F), s(0x0110), s(0x0131)
            lens_make, lens_model = es(0xA432), es(0xA433)
            if make:
                meta["make"] = make
            if model:
                meta["model"] = model
            if software and (not make or software.lower() != make.lower()):
                meta["software"] = software
            lens = " ".join(x for x in (lens_make, lens_model) if x).strip()
            if lens:
                meta["lens"] = lens
            aperture = num(0x829D, 1)  # FNumber
            shutter = num(0x829A, 1)  # ExposureTime (s)
            iso = num(0x8827, 1)  # ISOSpeedRatings
            focal = num(0x920A, 1)  # FocalLength (mm)
            if aperture:
                meta["aperture"] = round(aperture, 2)
            if shutter and shutter > 0:
                meta["shutter_s"] = float(shutter)
            if iso:
                meta["iso"] = int(iso)
            if focal:
                meta["focal_length_mm"] = round(focal, 1)

            try:
                gps_ifd = exif.get_ifd(0x8825)  # GPSInfo
                if gps_ifd is not None:
                    lat, lon = _gps_decimal(gps_ifd)
                    if lat is not None and lon is not None:
                        meta["lat"] = round(lat, 6)
                        meta["lon"] = round(lon, 6)
            except Exception:
                pass  # intentional: a failure here must not break the caller
    except Exception:
        pass  # unreadable/corrupt image → basic file info only
    return meta


# Backwards-compatible private alias (router anchors used _read_meta).
_read_meta = read_meta
