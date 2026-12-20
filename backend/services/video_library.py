"""EthOS NAS — Videos library service (walk, ffprobe, thumbnails).

Extracted from ``routers/video_station.py`` (#195, split of #25) so the router
stays thin: this module owns the bounded library walk (single level plus the
"All Videos" recursive view), its short-TTL shared cache, the ffprobe metadata
cache and the ffmpeg thumbnail pipeline. Library config (roots/options) stays
in the router and is passed in as parameters; path scoping is enforced here
through ``services/path_scope.py`` exactly like before.

No behaviour change: identical JSON contracts for /library, /browse, /home,
/bootstrap, /info and /thumbnail.
"""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import HTTPException

from backend.config import settings
from backend.services import json_store, path_scope
from backend.services.metadata import service as metadata_service
from backend.services.video_metadata import parse_video_name

logger = logging.getLogger("ethos-nas.services.video_library")

# settings.DATA_DIR honors ETHOS_DATA_DIR so isolated test instances don't
# clobber production state (was hardcoded to backend/data/).
DATA_DIR = settings.DATA_DIR

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".mts", ".3gp"}
# Directories that never contain user video — skip them entirely so dev trees
# (node_modules, venvs) don't slow scans or pollute the library.
NON_MEDIA_DIRS = {"node_modules", "venv", ".venv"}

THUMB_DIR = DATA_DIR / "video_thumbs"
INFO_CACHE_FILE = DATA_DIR / "video_info_cache.json"

_INFO_STORE = json_store.get(INFO_CACHE_FILE)  # {path: info}

# Caps for the bounded "All Videos" recursive walk.
ALL_VIDEOS_MAX_DEPTH = 8
ALL_VIDEOS_MAX_FILES = 10000

FFMPEG_BIN = shutil.which("ffmpeg")
FFPROBE_BIN = shutil.which("ffprobe")


# ── Video detection ───────────────────────────────────────────────────────────


def looks_like_transport_stream(path: str) -> bool:
    """True when a .ts/.mts file actually looks like an MPEG-2 transport
    stream. The .ts extension is shared with TypeScript source, which shows
    up en masse under /home in dev checkouts; real TS video has the 0x47 sync
    byte at every 188-byte packet boundary."""
    try:
        with open(path, "rb") as f:
            head = f.read(188 * 4)
    except OSError:
        return False
    if len(head) < 188 * 3:
        return False
    return all(head[i] == 0x47 for i in (0, 188, 376))


def is_video_file(name: str, path: str) -> bool:
    """Extension check + content sniff for the ambiguous .ts/.mts extensions."""
    ext = os.path.splitext(name)[1].lower()
    if ext not in VIDEO_EXTS:
        return False
    if ext in (".ts", ".mts"):
        return looks_like_transport_stream(path)
    return True


def _allowed_read(abs_path: str) -> bool:
    """Own scope or a received share — read-only browsing endpoints."""
    try:
        path_scope.sanitize_read(abs_path)
        return True
    except HTTPException:
        return False


# ── Library walking ───────────────────────────────────────────────────────────


def list_dir(path: str, query: str = "") -> dict:
    """One directory level: subfolders (that contain videos somewhere below or
    are roots of interest) + video files directly inside."""
    abs_path = os.path.abspath(os.path.expanduser(path))
    if not _allowed_read(abs_path):
        raise HTTPException(status_code=403, detail="Path outside allowed roots")
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=404, detail="Folder not found")

    q = query.lower()
    folders: list[dict] = []
    videos: list[dict] = []
    try:
        entries = sorted(os.scandir(abs_path), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Permission denied") from exc

    for entry in entries:
        name = entry.name
        if name.startswith(".") or name in NON_MEDIA_DIRS:
            continue
        try:
            if entry.is_dir(follow_symlinks=False) and dir_has_videos(entry.path, max_files=200):
                # Only show folders that actually contain video content below.
                folders.append({"name": name, "path": os.path.join(abs_path, name)})
            elif (
                entry.is_file(follow_symlinks=True) and is_video_file(name, entry.path) and (not q or q in name.lower())
            ):
                st = entry.stat()
                item = {
                    "name": name,
                    "path": entry.path,
                    "size": st.st_size,
                    "modified": int(st.st_mtime),
                }
                item.update(parse_video_name(name, folder=os.path.basename(abs_path)))
                videos.append(item)
        except OSError:
            continue

    metadata_service.attach(videos)
    return {
        "path": abs_path,
        "parent": os.path.dirname(abs_path) if abs_path != os.path.dirname(abs_path) else None,
        "folders": folders,
        "videos": videos,
    }


def dir_has_videos(path: str, max_files: int = 200) -> bool:
    """Cheap check used to prune empty branches from the folder listing."""
    seen = 0
    stack = [path]
    while stack and seen < max_files:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name in NON_MEDIA_DIRS:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=True):
                            seen += 1
                            if is_video_file(name, entry.path):
                                return True
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def walk_all(roots: list[str], query: str = "") -> dict:
    """Bounded recursive walk over all configured roots (the 'All Videos' view)."""
    q = query.lower()
    videos: list[dict] = []

    for root in roots:
        if not os.path.isdir(root):
            continue
        stack = [(root, 0)]
        while stack and len(videos) < ALL_VIDEOS_MAX_FILES:
            cur, depth = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            for entry in sorted(entries, key=lambda e: e.name.lower()):
                name = entry.name
                if name.startswith(".") or name in NON_MEDIA_DIRS:
                    continue
                try:
                    if (
                        entry.is_dir(follow_symlinks=False)
                        and depth + 1 < ALL_VIDEOS_MAX_DEPTH
                        and len(videos) < ALL_VIDEOS_MAX_FILES
                    ):
                        stack.append((entry.path, depth + 1))
                    elif (
                        entry.is_file(follow_symlinks=True)
                        and is_video_file(name, entry.path)
                        and (not q or q in name.lower())
                    ):
                        st = entry.stat()
                        item = {
                            "name": name,
                            "path": entry.path,
                            "folder": cur,
                            "size": st.st_size,
                            "modified": int(st.st_mtime),
                        }
                        item.update(parse_video_name(name, folder=os.path.basename(cur)))
                        videos.append(item)
                except OSError:
                    continue

    # Top-level folders of each root (for the sidebar-style navigation).
    top_folders = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            with os.scandir(root) as it:
                for entry in sorted(it, key=lambda e: e.name.lower()):
                    if (
                        entry.is_dir(follow_symlinks=False)
                        and not entry.name.startswith(".")
                        and entry.name not in NON_MEDIA_DIRS
                        and dir_has_videos(entry.path)
                    ):
                        top_folders.append({"name": entry.name, "path": entry.path})
        except OSError:
            continue

    metadata_service.attach(videos)
    return {
        "path": None,
        "parent": None,
        "folders": top_folders,
        "videos": videos,
        "truncated": len(videos) >= ALL_VIDEOS_MAX_FILES,
    }


# ── Library cache (one walk shared by /home, /library, /bootstrap) ────────────

_LIB_CACHE: dict = {"key": None, "ts": 0.0, "listing": None}
_LIB_CACHE_TTL = 10.0
_lib_cache_lock = asyncio.Lock()


async def walk_all_cached(roots: list[str], query: str = "", *, refresh: bool = False) -> dict:
    """One bounded walk shared by home/library/bootstrap for a short TTL."""
    key = tuple(roots)
    cached = _LIB_CACHE.get("listing")
    now = time.monotonic()
    if (
        not refresh
        and cached is not None
        and _LIB_CACHE.get("key") == key
        and now - float(_LIB_CACHE.get("ts") or 0) < _LIB_CACHE_TTL
    ):
        listing = cached
    else:
        async with _lib_cache_lock:
            cached = _LIB_CACHE.get("listing")
            now = time.monotonic()
            if (
                not refresh
                and cached is not None
                and _LIB_CACHE.get("key") == key
                and now - float(_LIB_CACHE.get("ts") or 0) < _LIB_CACHE_TTL
            ):
                listing = cached
            else:
                listing = await asyncio.to_thread(walk_all, roots, "")
                _LIB_CACHE.update(key=key, ts=time.monotonic(), listing=listing)
    if not query:
        return listing
    q = query.lower()
    return {
        **listing,
        "videos": [v for v in listing.get("videos", []) if q in (v.get("name") or "").lower()],
    }


def home_payload(videos: list[dict], resumes: dict, limit: int) -> dict:
    """Jellyfin-style Continue Watching + Recently Added rows."""
    cw: list[tuple[float, dict]] = []
    for v in videos:
        r = resumes.get(v["path"])
        if not r or not r.get("duration"):
            continue
        t = float(r.get("time") or 0)
        d = float(r["duration"])
        if t < 5 or t >= d * 0.97:
            continue
        item = {**v, "resume_time": round(t, 2), "resume_duration": round(d, 2)}
        cw.append((float(r.get("updated_at") or 0), item))
    cw.sort(key=lambda x: x[0], reverse=True)
    recently = sorted(videos, key=lambda v: v.get("modified") or 0, reverse=True)[:limit]
    return {"continue_watching": [it for _, it in cw[:limit]], "recently_added": recently}


# ── Folder picker helpers (used by /browse) ───────────────────────────────────


def root_folder_entries(roots: list[str]) -> list[dict]:
    """Top level of every root the caller may use: path, display name and the
    subdirectory names of each root (folder picker)."""
    out = []
    for r in roots:
        if not os.path.isdir(r):
            continue
        try:
            entries = sorted(
                (e.name for e in os.scandir(r) if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                key=str.lower,
            )
        except OSError:
            continue
        out.append({"path": r, "name": os.path.basename(r) or r, "folders": entries})
    return out


def subdir_names(base: str) -> list[str]:
    """Subdirectory names of one folder; ``PermissionError`` propagates so the
    router can map it to a 403."""
    return sorted(
        (e.name for e in os.scandir(base) if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
        key=str.lower,
    )


# ── ffprobe / ffmpeg helpers ──────────────────────────────────────────────────

_info_cache_lock = asyncio.Lock()


def _load_info_cache() -> dict:
    data = _INFO_STORE.load()
    return data if isinstance(data, dict) else {}


def _save_info_cache(cache: dict) -> None:
    # Keep the cache bounded before persisting.
    if len(cache) > 500:
        items = sorted(cache.items(), key=lambda kv: kv[1].get("checked_at", 0))
        for k, _ in items[: len(cache) - 400]:
            cache.pop(k, None)
    _INFO_STORE.save(cache)


def ffprobe_sync(abs_path: str) -> dict:
    """Run ffprobe and reduce to the fields the UI needs."""
    cmd = [FFPROBE_BIN, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", abs_path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()[:300]}")
    try:
        data = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, TypeError) as exc:
        # Unparseable ffprobe output is a probe failure like any other — the
        # caller maps it to a 502; never leak a raw decode error.
        raise RuntimeError(f"ffprobe returned unparseable output: {exc}") from exc

    fmt = data.get("format") or {}
    vstream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    astreams = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    astream = astreams[0] if astreams else None

    def _int(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    def _rate(v):
        try:
            num, _, den = str(v or "").partition("/")
            return round(float(num) / float(den or 1), 3)
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0

    info = {
        "duration": _int(fmt.get("duration")),
        "width": _int((vstream or {}).get("width")),
        "height": _int((vstream or {}).get("height")),
        "fps": _rate((vstream or {}).get("avg_frame_rate") or (vstream or {}).get("r_frame_rate")),
        "video_codec": (vstream or {}).get("codec_name"),
        "pix_fmt": (vstream or {}).get("pix_fmt"),
        # HDR needs tone mapping before 8-bit H.264; interpolated transfer
        # functions (smpte2084 = HDR10, arib-std-b67 = HLG) are the signal.
        "color_transfer": (vstream or {}).get("color_transfer"),
        "color_primaries": (vstream or {}).get("color_primaries"),
        "color_space": (vstream or {}).get("color_space"),
        "audio_codec": (astream or {}).get("codec_name"),
        "bitrate": _int(fmt.get("bit_rate")),
        # Every audio stream, in file order — index is the position among
        # audio streams and maps directly to ffmpeg's `0:a:<index>`.
        "audio_tracks": [
            {
                "index": i,
                "codec": (s.get("codec_name") or "").lower(),
                "language": ((s.get("tags") or {}).get("language") or "").strip().lower()[:3],
                "channels": _int(s.get("channels")),
                # Układ kanałów decyduje o AAC: „5.1(side)” (typowy dla DD+ w
                # WEB-DL) nie ma odpowiednika w MPEG-4, więc ffmpeg zapisuje PCE,
                # którego przeglądarki nie przyjmują w MSE.
                "channel_layout": (s.get("channel_layout") or "").strip().lower(),
                # Rola audio (np. "commentary", "main", "dub") — ffprobe wystawia
                # ją w stream tags. Pomaga rozróżnić ścieżki o tym samym kodzie
                # języka (np. PL main + PL commentary). Puste/null = brak metadanych.
                "role": ((s.get("tags") or {}).get("role") or "").strip().lower(),
            }
            for i, s in enumerate(astreams)
        ],
    }
    return info


async def probe(abs_path: str) -> dict:
    """ffprobe with disk cache keyed by path, validated against mtime+size."""
    try:
        st = os.stat(abs_path)
    except OSError as exc:
        raise HTTPException(status_code=404, detail=f"File not found ({exc})") from exc

    key = abs_path
    async with _info_cache_lock:
        cache = _load_info_cache()
        hit = cache.get(key)
        # schema 3 added pix_fmt, schema 4 channel_layout, schema 5 fps/HDR
        # metadata; older entries are treated as misses.
        if hit and hit.get("schema") == 5 and hit.get("mtime") == st.st_mtime and hit.get("size") == st.st_size:
            return {k: v for k, v in hit.items() if k not in ("mtime", "size", "schema")}

    try:
        info = await asyncio.to_thread(ffprobe_sync, abs_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="ffprobe is not installed on the server") from exc
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", abs_path, exc)
        raise HTTPException(status_code=502, detail=f"Could not probe file: {exc}") from exc

    async with _info_cache_lock:
        cache = _load_info_cache()
        cache[key] = {
            "schema": 5,
            "mtime": st.st_mtime,
            "size": st.st_size,
            "checked_at": time.time(),
            **info,
        }
        try:
            _save_info_cache(cache)
        except Exception as exc:
            logger.warning("Could not persist info cache: %s", exc)
    return info


def thumb_key(abs_path: str, st) -> Path:
    h = hashlib.sha256(f"{abs_path}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    return THUMB_DIR / f"{h}.jpg"


def make_thumb_sync(
    abs_path: str,
    out_file: Path,
    width: int,
    duration: int | None,
    seek_override: float | None = None,
) -> None:
    """Grab one frame with ffmpeg. Seeks to ~10% (or 2s) so the first black
    frames of long intros are skipped. ``seek_override`` (sekundy) służy do
    podglądu klatki przy przewijaniu — wtedy bierzemy dokładnie ten moment."""
    if seek_override is not None:
        seek = max(0.0, seek_override)
    else:
        seek = min(2.0, max(0.5, (duration or 10) * 0.1)) if duration else 2.0
    # -f image2 is mandatory: the temp filename ends in .tmp, which ffmpeg
    # cannot use to infer the output format ("Unable to choose an output
    # format" → exit 234 before any frame is written).
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{seek:.2f}",
        "-i",
        abs_path,
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:-2",
        "-q:v",
        "5",
        "-f",
        "image2",
        str(out_file),
    ]
    subprocess.run(cmd, capture_output=True, timeout=40)


async def thumbnail_file(abs_path: str, width: int, seek: float) -> Path:
    """One-frame JPEG via ffmpeg, cached on disk keyed by path+mtime+size.

    Raises 404 when ffmpeg is missing or the grab fails — the UI falls back to
    a generic icon. ``seek`` < 0 picks the default ~10% frame; ``seek`` >= 0
    buckets the cache key per 5 s so dragging a preview never creates hundreds
    of files.
    """
    if not FFMPEG_BIN:
        raise HTTPException(status_code=404, detail="ffmpeg not available")
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    try:
        st = os.stat(abs_path)
    except OSError as exc:
        # File vanished between the isfile check and the stat (race).
        raise HTTPException(status_code=404, detail=f"File not found ({exc})") from exc
    out_file = thumb_key(abs_path, st)
    if seek >= 0:
        bucket = int(seek // 5) * 5
        out_file = out_file.with_name(out_file.stem + f"_t{bucket}.jpg")
    if out_file.exists() and out_file.stat().st_size > 0:
        return out_file

    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    duration = None
    try:
        info = await probe(abs_path)
        duration = info.get("duration")
    except HTTPException:
        pass  # probe failed — still try a blind grab at 2s

    tmp_file = out_file.with_suffix(".jpg.tmp")
    try:
        await asyncio.to_thread(
            make_thumb_sync,
            abs_path,
            tmp_file,
            width,
            duration,
            (int(seek // 5) * 5) if seek >= 0 else None,
        )
        if not (tmp_file.exists() and tmp_file.stat().st_size > 0):
            raise RuntimeError("empty frame")
        os.replace(tmp_file, out_file)
    except Exception as exc:
        logger.warning("Thumbnail failed for %s: %s", abs_path, exc)
        tmp_file.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="Could not generate thumbnail") from exc

    return out_file
