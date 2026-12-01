"""EthOS NAS — export a music playlist as a ZIP the user can keep.

The ZIP contains the audio files, a `playlist.m3u8` (so other players import it
verbatim) and a `README.txt` listing what happened. It is built in a temporary
file and served with `FileResponse` (Range-capable, streamed from disk), then
removed by a background task: a 2 GiB archive assembled in memory would hurt a
NAS much more than a short-lived file next to the library.

Only files that exist in the NAS library are exported: a track that lives only
in YouTube (never downloaded on the NAS) is listed as skipped instead of failing
the whole request.
"""

import logging
import re
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple

from backend.services import music_library

logger = logging.getLogger("ethos-nas.services.music_export")

MAX_FILES = 300
MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_SAFE = re.compile(r"[^A-Za-z0-9 ._()\[\]-]+")


class ExportTooLarge(Exception):
    """The playlist exceeds the archive limits (files or bytes)."""


def _safe_name(text: str, limit: int = 120) -> str:
    cleaned = _SAFE.sub(" ", str(text or "")).strip()
    return (cleaned or "track")[:limit]


def _int(value, default: int = 0) -> int:
    """Tolerant int for metadata that may arrive as a string (`"1:23"` → default)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _m3u8(entries: List[Tuple[str, int]]) -> str:
    """`#EXTM3U` + one `#EXTINF:<seconds>,<file>` line per exported file."""
    lines = ["#EXTM3U", "#PLAYLIST:EthOS Music"]
    for name, seconds in entries:
        lines.append(f"#EXTINF:{_int(seconds, -1)},{Path(name).stem}")
        lines.append(name)
    return "\n".join(lines) + "\n"


def _match_track(track: dict, by_video: Dict[str, dict], by_title: Dict[str, dict]) -> dict | None:
    video = str(track.get("video_id") or track.get("id") or "").strip()
    if video and video in by_video:
        return by_video[video]
    title = str(track.get("title") or "").strip().casefold()
    if title and title in by_title:
        return by_title[title]
    return None


def build_zip(playlist: dict) -> Tuple[Path, str, int, List[str]]:
    """Create the archive for `playlist`. Returns (path, download name, files, skipped)."""
    items = music_library.library_items_cached()
    by_video: Dict[str, dict] = {}
    by_title: Dict[str, dict] = {}
    for item in items:
        if item.get("video_id"):
            by_video[str(item["video_id"])] = item
        by_title[str(item.get("title") or "").strip().casefold()] = item

    folder = music_library.music_dir()
    tracks = [t for t in (playlist.get("tracks") or []) if isinstance(t, dict)]
    picked: List[Tuple[dict, dict]] = []
    skipped: List[str] = []
    seen: Dict[str, int] = {}
    total = 0
    for track in tracks:
        item = _match_track(track, by_video, by_title)
        audio = folder / str(item["name"]) if item else None
        if not item or audio is None or not audio.is_file():
            skipped.append(str(track.get("title") or track.get("id") or "?"))
            continue
        size = int(item.get("size") or 0) or audio.stat().st_size
        if len(picked) >= MAX_FILES or total + size > MAX_BYTES:
            raise ExportTooLarge(f"{len(picked) + 1} plików / {total + size} B")
        picked.append((item, track))
        total += size

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    playlist_name = _safe_name(playlist.get("name") or "playlista", 60).replace(" ", "-").lower() or "playlista"
    download_name = f"ethos-music-{playlist_name}-{stamp}.zip"

    handle = tempfile.NamedTemporaryFile(prefix="ethos-music-export-", suffix=".zip", delete=False)
    handle.close()
    path = Path(handle.name)
    entries: List[Tuple[str, int]] = []
    try:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for index, (item, track) in enumerate(picked, start=1):
                audio = folder / str(item["name"])
                suffix = audio.suffix or ".m4a"
                stem = music_library.clean_stem(track.get("title") or item.get("title") or "", track.get("artist") or item.get("artist") or "")
                base = f"{index:02d} - {_safe_name(stem or item['name'])}"
                name = f"{base}{suffix}"
                if name in seen:
                    seen[name] += 1
                    name = f"{base} ({seen[name]}){suffix}"
                else:
                    seen[name] = 1
                archive.write(audio, arcname=name)
                entries.append((name, _int(track.get("duration") or item.get("duration") or 0)))
            archive.writestr("playlist.m3u8", _m3u8(entries))
            archive.writestr("README.txt", _readme(playlist, entries, skipped, total))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    logger.info("music export: %d files, %d skipped, %d bytes (%s)", len(entries), len(skipped), total, download_name)
    return path, download_name, len(entries), skipped


def _readme(playlist: dict, entries: List[Tuple[str, int]], skipped: List[str], total: int) -> str:
    lines = [
        f"EthOS Music — playlista: {playlist.get('name') or '(bez nazwy)'}",
        f"Wygenerowano: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"Plików: {len(entries)} · {total / (1024 * 1024):.1f} MiB",
        "",
        "Zawartość: pliki audio + playlist.m3u8 (otwórz w dowolnym odtwarzaczu) + ten plik.",
    ]
    if skipped:
        lines += ["", "Pominięte (brak pliku w bibliotece NAS):"]
        lines += [f"  - {name}" for name in skipped[:200]]
    return "\n".join(lines) + "\n"
