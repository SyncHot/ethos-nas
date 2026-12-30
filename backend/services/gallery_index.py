"""EthOS NAS — Gallery index service (SQLite index + EXIF + incremental scan).

Extracted from `backend/routers/gallery.py` (#192, slice 1/3 of #22) so the
index layer follows the repo rule "new logic lives in backend/services/" and
the router keeps only endpoints + thin delegation. Ownership decision: the
per-identity library state (`_Library`, `_library()`) moves here together with
the index — the scan workers need it and services must not import routers.
The router re-exports every name below, so existing callers (moments.py,
files.py) and tests keep their anchors.

What lives here:
- Per-account library registry (`_Library`, `_library()`) — config/albums
  stores, the SQLite index DB path and the in-memory item list.
- Config loading (`DEFAULT_CONFIG`, `_load_config_from`) and the caller's
  path-scope check (`_is_allowed`) used by the scan workers.
- SQLite persistence: schema + all ALTER migrations (`_db_connect`), the
  best-effort load of a persisted index (`_load_library_index`).
- EXIF extraction (taken date, camera, GPS) and video duration probing.
- Incremental scan/rescan workers (`_scan_root`, `_do_scan`, `_run_rescan`,
  `_ensure_fresh_index`): only new/changed files (size+mtime diff) are re-read,
  deleted files are dropped, unchanged rows keep their EXIF dates.

API responses are unchanged — this is a pure code move.
"""

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import HTTPException
from PIL import Image

from backend.services import gallery_private, json_store, path_scope, task_registry, user_data

logger = logging.getLogger("ethos-nas.services.gallery_index")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".wmv", ".flv"}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS

DEFAULT_CONFIG = {
    "folders": [],
    "options": {"sort": "date_desc", "include_videos": True, "grid_size": "medium"},
    "private_pin": {},  # {salt, hash, enc_salt} — see the router's Private PIN section
}


@dataclass
class _Library:
    """One account's gallery: config, albums, index DB and in-memory state."""

    username: str
    config_store: json_store.Store
    albums_store: json_store.Store
    db_path: Path
    state: dict = field(
        default_factory=lambda: {
            "items": [],  # dicts: path,name,folder,size,modified,type,taken
            "scanned_at": 0.0,  # epoch of last finished scan
            "scanning": False,  # background walk in flight?
            "progress": {"dirs": 0, "added": 0, "changed": 0, "removed": 0},
        }
    )
    loaded_config_signature: object | None = None
    last_auto_rescan_at: float = 0.0


_LIBRARIES: dict[str, _Library] = {}
_LIBRARIES_LOCK = threading.Lock()


def _library(username: str | None = None) -> _Library:
    """The caller's gallery library (created and loaded on first use)."""
    name = user_data.safe_username(username or user_data.current_username())
    with _LIBRARIES_LOCK:
        lib = _LIBRARIES.get(name)
        if lib is None:
            lib = _Library(
                username=name,
                config_store=user_data.user_store("gallery_config.json", dict, version=1, username=name),
                albums_store=user_data.user_store("albums.json", list, username=name),
                db_path=user_data.user_path("gallery_index.db", name),
            )
            _LIBRARIES[name] = lib
            _load_library_index(lib)
        return lib


def _load_config_from(store: json_store.Store) -> dict:
    """Read a gallery config store; a corrupt file is quarantined by json_store."""
    data = store.load()
    try:
        if not data:
            raise ValueError("empty config")
        if not isinstance(data, dict):
            raise ValueError("config root is not an object")
        folders = data.get("folders") or []
        options = data.get("options") or {}
        pin = data.get("private_pin") or {}
        return {
            "folders": [f for f in folders if isinstance(f, dict) and f.get("path")],
            "options": {
                **DEFAULT_CONFIG["options"],
                **{k: v for k, v in options.items() if k in DEFAULT_CONFIG["options"]},
            },
            "private_pin": {
                k: pin[k] for k in ("salt", "hash", "enc_salt") if isinstance(pin, dict) and isinstance(pin.get(k), str)
            },
        }
    except Exception as exc:
        logger.warning("Gallery config unusable (%s) — using defaults", exc)
        return json.loads(json.dumps(DEFAULT_CONFIG))


def _is_allowed(abs_path: str) -> bool:
    """True when the caller's own path scope accepts `abs_path`."""
    try:
        path_scope.sanitize(abs_path)
        return True
    except HTTPException:
        return False


# ── Index state (per-identity view) + rescan throttle ────────────────────────

_INDEX_LOCK = asyncio.Lock()
AUTO_RESCAN_MIN_INTERVAL = 30.0


class _IndexState:
    """Per-identity view of the current account's in-memory index state."""

    def __getitem__(self, key):
        return _library().state[key]

    def __setitem__(self, key, value):
        _library().state[key] = value

    def get(self, key, default=None):
        return _library().state.get(key, default)


_index_state = _IndexState()


def _config_signature(cfg: dict):
    return (tuple(f["path"] for f in cfg["folders"]), bool(cfg["options"].get("include_videos", True)))


# ── Index persistence (SQLite) + EXIF extraction ─────────────────────────────


def _db_path() -> Path:
    return _library().db_path


def _db_connect(path: Path | None = None) -> sqlite3.Connection:
    """Open a media index database, creating the schema if needed."""
    target = Path(path) if path is not None else _db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15.0)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS media (
               path     TEXT PRIMARY KEY,
               name     TEXT NOT NULL,
               folder   TEXT NOT NULL,
               size     INTEGER NOT NULL,
               mtime    REAL NOT NULL,
               type     TEXT NOT NULL,
               taken_at REAL
           )"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    # Migration for pre-existing databases: per-item privacy flag.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    if "private" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
    # Migration for pre-existing databases: per-item favorite flag.
    if "favorite" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")
    # Migration for pre-existing databases: camera make/model (search, P0.9).
    if "camera" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN camera TEXT NOT NULL DEFAULT ''")
    # Migration: GPS coordinates (EXIF GPS IFD, captured at scan time).
    if "lat" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN lat REAL")
    if "lon" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN lon REAL")
    # Migration: video duration in seconds (ffprobe at scan time).
    if "duration" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN duration REAL")
    # Migration: per-photo sharpness score (Photos ML engine, #177). NULL =
    # never scored; the analysis pass fills gaps, rescans never reset it.
    if "sharpness" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN sharpness REAL")
    # Migration: live photo / motion photo pair linkage.
    if "pair_path" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN pair_path TEXT")
    return conn


def _load_library_index(lib: _Library) -> None:
    """Best-effort load of one account's persisted index."""
    try:
        if lib.db_path.exists():
            conn = _db_connect(lib.db_path)
            try:
                rows = conn.execute(
                    "SELECT path,name,folder,size,mtime,type,taken_at,private,favorite,camera,lat,lon,duration,sharpness,pair_path FROM media"
                ).fetchall()
                meta = conn.execute("SELECT value FROM meta WHERE key='scanned_at'").fetchone()
            finally:
                conn.close()
            lib.state["items"] = [
                {
                    "path": p,
                    "name": n,
                    "folder": f,
                    "size": s,
                    "modified": m,
                    "type": t,
                    "taken": ta,
                    "private": bool(pv),
                    "favorite": bool(fv),
                    "camera": cam or "",
                    "lat": lat,
                    "lon": lon,
                    "duration": dur,
                    "sharpness": shp,
                    "pair_path": pp,
                }
                for (p, n, f, s, m, t, ta, pv, fv, cam, lat, lon, dur, shp, pp) in rows
            ]
            if meta:
                lib.state["scanned_at"] = float(meta[0])
    except Exception as exc:
        logger.warning("Gallery index unreadable for %s (%s) — starting empty", lib.username, exc)
    lib.loaded_config_signature = _config_signature(_load_config_from(lib.config_store))


def _gps_decimal(gps_ifd):
    """GPS IFD → (lat, lon) in decimal degrees; None when absent/unreadable."""

    def _rat(v):
        """Fraction | tuple(n, d) | int/float → float."""
        if isinstance(v, (int, float)):
            return float(v)
        if hasattr(v, "numerator"):  # Fraction / IFDRational
            return float(v)
        if isinstance(v, tuple) and len(v) == 2:
            return float(v[0]) / float(v[1]) if v[1] else 0.0
        return None

    def conv(val):
        try:
            d, m, s = _rat(val[0]), _rat(val[1]), _rat(val[2])
            if d is None or m is None or s is None:
                return None
            return d + m / 60.0 + s / 3600.0
        except Exception:
            return None

    lat = lon = None
    try:
        lv, lr = gps_ifd.get(2), str(gps_ifd.get(1) or "N")
        if lv is not None:
            v = conv(lv)
            if v is not None and lr.upper().startswith("S"):
                v = -v
            lat = v
        vv, vr = gps_ifd.get(4), str(gps_ifd.get(3) or "E")
        if vv is not None:
            v = conv(vv)
            if v is not None and vr.upper().startswith("W"):
                v = -v
            lon = v
    except Exception:
        pass  # intentional: a failure here must not break the caller
    return lat, lon


# EXIF date tags: DateTimeOriginal (36867), then plain DateTime (306).
_EXIF_DATE_TAGS = (36867, 306)


def _parse_exif_datetime(raw: str) -> Optional[float]:
    """'YYYY:MM:DD HH:MM:SS' camera-local time → epoch seconds."""
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw.strip(), fmt).timestamp()
        except ValueError:
            continue
    return None


def _extract_camera(exif) -> Optional[str]:
    """'Make Model' from EXIF tags 271/272; None when absent.

    Some cameras pad these strings with NUL bytes — strip those and collapse
    whitespace so search matches cleanly.
    """
    try:
        parts = []
        for p in (exif.get(271), exif.get(272)):
            if not isinstance(p, str):
                continue
            clean = " ".join(p.replace("\x00", " ").split())
            if clean:
                parts.append(clean)
        return " ".join(parts) or None
    except Exception:
        return None


def _extract_exif_meta(path: str):
    """EXIF capture date + camera string from a single open.

    Returns (taken_at|None, camera|None). Only called for new/changed files
    during a scan, so the cost is paid once per file lifetime — the same
    trade-off the timeline UI makes.
    """
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            taken = None
            sources: list = [exif]  # Exif IFDs (main + Exif sub-IFD)
            try:  # DateTimeOriginal lives in the Exif sub-IFD on most cameras
                sub = exif.get_ifd(0x8769)
                if sub:
                    sources.append(sub)
            except Exception:
                pass  # intentional: a failure here must not break the caller
            for src in sources:
                for tag in _EXIF_DATE_TAGS:
                    try:
                        raw = src.get(tag)
                    except Exception:
                        raw = None
                    if isinstance(raw, str):
                        ts = _parse_exif_datetime(raw)
                        if ts is not None:
                            taken = ts
                            break
                if taken is not None:
                    break
            gps = None
            try:  # GPS lives in the GPS sub-IFD (0x8825)
                gps_ifd = exif.get_ifd(0x8825)
                if gps_ifd is not None:
                    gps = _gps_decimal(gps_ifd)
            except Exception:
                pass  # intentional: a failure here must not break the caller
            return taken, _extract_camera(exif), gps
    except Exception:
        pass  # unreadable/corrupt EXIF → caller falls back to mtime
    return None, None, None


def _extract_taken_at(path: str) -> Optional[float]:
    """EXIF capture date of an image → epoch (local time); None if absent."""
    taken, _cam, _gps = _extract_exif_meta(path)
    return taken


_DURATION_CACHE: dict = {}  # (path, mtime) → seconds; ffprobe is expensive


def _probe_duration(path: str, mtime: float) -> Optional[float]:
    """Video duration via ffprobe (best-effort, cached per path+mtime)."""
    key = (path, mtime)
    if key in _DURATION_CACHE:
        return _DURATION_CACHE[key]
    dur = None
    try:
        import subprocess

        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if out.returncode == 0 and out.stdout.strip():
            dur = round(float(out.stdout.strip()), 2)
    except Exception:
        pass  # intentional: a failure here must not break the caller
    _DURATION_CACHE[key] = dur
    if len(_DURATION_CACHE) > 5000:
        _DURATION_CACHE.clear()
        _DURATION_CACHE[key] = dur
    return dur


def _scan_root(conn: sqlite3.Connection, root: str, progress: dict) -> set:
    """Incrementally index one configured folder (thread-pool safe).

    New/changed files are upserted (images get their EXIF taken date);
    unchanged files keep their existing row untouched. Returns the set of
    media paths still present under root, used for orphan cleanup.
    """
    cur = conn.cursor()
    prefix = root.rstrip("/") + "/"
    existing = {}
    try:
        for path, size, mtime, priv in cur.execute(
            "SELECT path,size,mtime,private FROM media WHERE path=? OR path LIKE ?", (root, prefix + "%")
        ):
            existing[path] = (size, mtime, bool(priv))
    except sqlite3.Error as exc:
        logger.warning("Gallery index read failed for %s: %s", root, exc)

    seen = set()
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            progress["dirs"] += 1
            dirnames[:] = [
                d for d in dirnames if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
            ]
            for fname in filenames:
                if fname.startswith("."):
                    continue
                # Encrypted private items live as <name>.ethos.enc — never index
                # them as media, but keep their (original-path) row alive so the
                # orphan cleanup below doesn't drop it on every rescan.
                if fname.endswith(gallery_private.ENC_SUFFIX):
                    base = fname[: -len(gallery_private.ENC_SUFFIX)]
                    bext = "." + base.rsplit(".", 1)[-1].lower() if "." in base else ""
                    if bext not in MEDIA_EXTS:
                        continue
                    enc_path = os.path.join(dirpath, fname)
                    orig = os.path.join(dirpath, base)
                    seen.add(orig)
                    # Self-heal: an encrypted file must be a private item.
                    # If its index row was lost (older indexer version / folder
                    # reconfiguration) restore it; if the row exists but lost
                    # its flag, set it — otherwise the photo is invisible in
                    # the Private section and broken in the normal gallery.
                    entry = existing.get(orig)
                    if entry is None:
                        try:
                            st = os.stat(enc_path)
                        except OSError:
                            continue
                        cur.execute(
                            """INSERT INTO media(path,name,folder,size,mtime,type,taken_at,camera,private)
                               VALUES(?,?,?,?,?,?,?, ?,1)""",
                            (
                                orig,
                                base,
                                dirpath,
                                int(st.st_size),
                                round(float(st.st_mtime), 3),
                                "video" if bext in VIDEO_EXTS else "image",
                                None,
                                "",
                            ),
                        )
                        progress["added"] += 1
                    elif not entry[2]:
                        cur.execute("UPDATE media SET private=1 WHERE path=?", (orig,))
                        progress["changed"] += 1
                    continue
                ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                if ext not in MEDIA_EXTS:
                    continue
                full_path = os.path.join(dirpath, fname)
                try:
                    st = os.stat(full_path)
                except OSError:
                    continue
                seen.add(full_path)
                size = int(st.st_size)
                mtime = round(float(st.st_mtime), 3)
                entry = existing.get(full_path)
                if entry is not None and entry[0] == size and entry[1] == mtime:
                    continue  # unchanged — keep indexed row (and its EXIF date)
                if ext in IMAGE_EXTS:
                    taken, camera, gps = _extract_exif_meta(full_path)
                    lat, lon = gps if gps else (None, None)
                else:
                    taken, camera, lat, lon = None, None, None, None
                dur = _probe_duration(full_path, mtime) if ext in VIDEO_EXTS else None
                cur.execute(
                    """INSERT INTO media(path,name,folder,size,mtime,type,taken_at,camera,lat,lon,duration)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(path) DO UPDATE SET
                         name=excluded.name, folder=excluded.folder,
                         size=excluded.size, mtime=excluded.mtime,
                         type=excluded.type, taken_at=excluded.taken_at,
                         camera=excluded.camera, lat=excluded.lat,
                         lon=excluded.lon, duration=excluded.duration""",
                    (
                        full_path,
                        fname,
                        dirpath,
                        size,
                        mtime,
                        "video" if ext in VIDEO_EXTS else "image",
                        taken,
                        camera or "",
                        lat,
                        lon,
                        dur,
                    ),
                )
                progress["added" if full_path not in existing else "changed"] += 1
    except PermissionError as exc:
        logger.warning("Gallery scan permission denied on %s: %s", root, exc)
    # Detect live photo / motion photo pairs (JPEG + MOV/MP4 same basename)
    try:
        for p in list(seen):
            ext = os.path.splitext(p)[1].lower()
            if ext not in IMAGE_EXTS:
                continue
            dirpath = os.path.dirname(p)
            basename = os.path.splitext(os.path.basename(p))[0]
            # candidate video extensions
            for vext in (".mov", ".mp4", ".m4v"):
                partner_path = os.path.join(dirpath, basename + vext)
                if os.path.isfile(partner_path) and partner_path in seen:
                    # link both sides
                    cur.execute("UPDATE media SET pair_path=? WHERE path=?", (partner_path, p))
                    cur.execute("UPDATE media SET pair_path=? WHERE path=?", (p, partner_path))
                    progress["changed"] += 2
                    break
        # clear stale pair links where partner vanished
        cur.execute("UPDATE media SET pair_path=NULL WHERE path LIKE ? AND pair_path NOT IN (SELECT path FROM media)", (prefix + "%",))
    except Exception as exc:
        logger.warning("Gallery live-photo pair detection failed for %s: %s", root, exc)
    return seen


def _do_scan(cfg: dict, username: str, role: str) -> None:
    """Incremental scan of one account's folders (runs in a worker thread).

    Incremental: upsert new/changed files, drop deleted ones, then
    re-materialise that account's in-memory index from its SQLite catalog.
    The worker carries the owner's identity so the path scope matches the
    folders that account configured.
    """
    with path_scope.identity_scope(username, role):
        _do_scan_scoped(cfg)


def _do_scan_scoped(cfg: dict) -> None:
    progress = _index_state["progress"]
    conn = _db_connect()
    try:
        seen_all = set()
        for folder in cfg["folders"]:
            root = folder["path"]
            if not _is_allowed(root) or not os.path.isdir(root):
                continue
            seen_all |= _scan_root(conn, root, progress)
        # Drop rows that vanished from disk. Only consider rows under roots
        # that were actually walked this pass — a root that is missing from
        # disk this scan (e.g. transient NFS/USB glitch) must not cause every
        # row it previously contributed to be treated as deleted.
        walked = [
            f["path"].rstrip("/") + "/" for f in cfg["folders"] if _is_allowed(f["path"]) and os.path.isdir(f["path"])
        ]
        if walked:
            cur = conn.cursor()
            # Fully parameterised prefix match: the walked roots travel as one
            # JSON array bound to a single ? (json_each), so no SQL text is
            # ever built from data. Semantics identical to the previous
            # "path LIKE ? OR path LIKE ? …" join.
            cand = cur.execute(
                "SELECT path FROM media WHERE EXISTS (SELECT 1 FROM json_each(?) w WHERE path LIKE w.value || '%')",
                (json.dumps(walked),),
            ).fetchall()
            stale = [p for (p,) in cand if p not in seen_all]
            if stale:
                cur.executemany("DELETE FROM media WHERE path=?", [(p,) for p in stale])
                progress["removed"] += len(stale)
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('scanned_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(time.time()),),
        )
        conn.commit()
        # conn (not the `cur` cursor above) — `cur` is only created when at
        # least one folder was walked; a rescan with zero walkable folders
        # (none configured, or all missing from disk) must still complete.
        rows = conn.execute(
            """SELECT path,name,folder,size,mtime,type,taken_at,private,favorite,camera,
                      lat,lon,duration,sharpness,pair_path
               FROM media ORDER BY COALESCE(taken_at, mtime) DESC"""
        ).fetchall()
    finally:
        conn.close()
    _index_state["items"] = [
        {
            "path": p,
            "name": n,
            "folder": f,
            "size": s,
            "modified": m,
            "type": t,
            "taken": ta,
            "private": bool(pv),
            "favorite": bool(fv),
            "camera": cam or "",
            "lat": lat,
            "lon": lon,
            "duration": dur,
            "sharpness": shp,
            "pair_path": pp,
        }
        for (p, n, f, s, m, t, ta, pv, fv, cam, lat, lon, dur, shp, pp) in rows
    ]
    _index_state["scanned_at"] = time.time()


async def _run_rescan() -> None:
    """Background incremental rescan of the caller's configured folders."""
    username, role = path_scope.current_identity()
    name = user_data.safe_username(username)
    lib = _library(name)
    cfg = _load_config_from(lib.config_store)
    sig = _config_signature(cfg)
    async with _INDEX_LOCK:
        if lib.state["scanning"]:
            return
        lib.state["scanning"] = True
        lib.state["progress"] = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
    try:
        await asyncio.get_running_loop().run_in_executor(None, _do_scan, cfg, name, role)
        lib.loaded_config_signature = sig
        logger.info("Gallery rescan complete for %s: %d items", name, len(lib.state["items"]))
        # NOTE (#405): the rescan deliberately does NOT feed the Photos ML
        # engine nor start the sharpness pass — analysis is an explicit action
        # (POST /api/gallery/ml/scan) so an engine installed after the last
        # rescan can still be fed without re-walking every folder.
    except Exception as exc:
        logger.error("Gallery rescan failed for %s: %s", name, exc)
    finally:
        async with _INDEX_LOCK:
            lib.state["scanning"] = False


def _ensure_fresh_index(force: bool = False) -> None:
    """Kick a background rescan if the index is missing/stale (fire and forget)."""
    lib = _library()
    cfg = _load_config_from(lib.config_store)
    sig = _config_signature(cfg)
    config_changed = lib.loaded_config_signature != sig
    empty_library = len(lib.state["items"]) == 0 and bool(cfg["folders"])
    if not (config_changed or empty_library or force):
        return
    if not cfg["folders"]:
        return
    if lib.state["scanning"]:
        return
    # An empty library would otherwise re-trigger a full walk on every /items
    # request — throttle auto-rescans to at most one per interval.
    now = time.time()
    if not force and not config_changed and (now - lib.last_auto_rescan_at) < AUTO_RESCAN_MIN_INTERVAL:
        return
    lib.last_auto_rescan_at = now
    # spawn() no-ops when there is no running loop (sync caller off-loop).
    task_registry.spawn(_run_rescan(), name="gallery-rescan")
