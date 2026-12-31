"""ReplayGain scanning and application for the Music library.

The scanner reads per-file ReplayGain tags (via ffprobe) and stores them
in the JSON store under `music_replaygain`. The frontend applies the gain
through the WebAudio graph so that album tracks play at equal perceived
loudness without affecting the native EQ/normalisation controls.
"""

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from backend.config import settings
from backend.services import json_store
from backend.services.music_library import music_dir

logger = logging.getLogger("ethos-nas.services.music_replaygain")
STORE_KEY = "music_replaygain"


def _store() -> json_store.Store:
    return json_store.get(Path(settings.DATA_DIR) / f"{STORE_KEY}.json", dict)


def _load_data() -> dict[str, Any]:
    data = _store().load()
    return data if isinstance(data, dict) else {}


def load_gain(track_id: str) -> Optional[float]:
    value = _load_data().get(track_id)
    return float(value) if isinstance(value, (int, float)) else None


def save_gain(track_id: str, gain_db: float) -> None:
    data = _load_data()
    data[track_id] = gain_db
    _store().save(data)

async def _ffprobe_gain(file_path: Path) -> Optional[float]:
    """Return ReplayGain gain in dB for a file using ffprobe, or None."""
    if not file_path.is_file():
        return None
    # ffprobe JSON output with tags
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        str(file_path),
    ]
    try:
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=5
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        info = json.loads(proc.stdout.decode())
    except Exception:
        return None
    tags = info.get("format", {}).get("tags", {})
    # Common tag names: REPLAYGAIN_TRACK_GAIN, REPLAYGAIN_ALBUM_GAIN
    key = "replaygain_track_gain"
    for k in ("REPLAYGAIN_TRACK_GAIN", "replaygain_track_gain"):
        if k in tags:
            key = k
            break
    gain_str = tags.get(key)
    if not gain_str:
        return None
    # Tag format: "-6.00 dB"
    try:
        gain_db = float(gain_str.split()[0])
    except Exception:
        return None
    return gain_db

async def scan_library() -> Dict[str, Any]:
    """Scan downloaded library for ReplayGain tags and store them."""
    folder = music_dir()
    results: Dict[str, Any] = {}
    for meta_file in folder.glob("*.meta.json"):
        audio_name = meta_file.name[: -len(".meta.json")]
        audio_path = folder / audio_name
        if not audio_path.is_file():
            continue
        track_id = audio_name
        gain = await _ffprobe_gain(audio_path)
        if gain is not None:
            save_gain(track_id, gain)
            results[track_id] = gain
    return results

def get_scan_summary() -> Dict[str, Any]:
    data = _load_data()
    return {
        "count": len(data),
        "tracks": data,
    }