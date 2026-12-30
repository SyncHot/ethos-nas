"""Downloads configuration: defaults, migration, normalization and I/O.

Extracted from `backend/routers/downloads.py` (TODO.md P2-01). The router and
the qBittorrent shim both use these functions; the store is `json_store`, so a
corrupt config is quarantined and a newer schema is never overwritten.
"""

import json
import logging
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Optional

from backend.config import settings
from backend.services import json_store, path_scope, user_data
from backend.services.download_providers import (
    CAP_LINK_UNLOCK,
    CAP_TORRENTS,
    ids_by_capability,
    link_provider,
    primary_secret,
    provider_credentials,
    torrent_provider,
)

logger = logging.getLogger("ethos-nas.services.download_config")

# Torrent-capable providers (legacy name kept for importers); hoster-link
# providers are tracked separately since config v9.
DEBRID_PROVIDERS = ids_by_capability(CAP_TORRENTS)
LINK_PROVIDERS = ids_by_capability(CAP_LINK_UNLOCK)

DATA_DIR = settings.DATA_DIR
CONFIG_FILE = DATA_DIR / "downloads_config.json"

DEFAULT_CONFIG = {
    "download_dir": str(Path.home() / "Downloads"),
    "max_concurrent": 3,
    "auto_download_debrid": True,  # auto-pull cached debrid files to the NAS
    "auto_retry": True,  # re-queue transient failures with backoff
    "retry_max": 3,  # retries after the first failure (0 = never)
    "retry_delay": 60,  # base seconds; doubled per attempt
    "duplicate_policy": "rename",  # rename | skip | overwrite when the target file exists
    "auto_extract": True,  # unpack completed archives next to the download
    "auto_extract_delete": True,  # remove archive sources after a successful extraction
    "auto_cleanup_fake_torrent": False,  # remove bogus .torrent files after validation error (default off)
    "watch_folder": "",  # legacy single watch folder — migrated into watch_folders on load
    "watch_enabled": False,  # master switch for the watch-folder scanners
    "watch_folders": [  # watched dirs; entry: {name, folder, destination}
        {"name": "Default", "folder": "", "destination": ""},  # "" destination = save into the watched folder itself
    ],
    "schedule": {  # only start transfers inside this daily window
        "enabled": False,
        "start": "01:00",  # HH:MM, local time
        "end": "06:00",  # may be earlier than start → overnight window
    },
    "speed_limit": {  # 0 = unlimited
        "global_bps": 0,
        "per_task_bps": 0,
    },
    "package_limits": {},  # {package_key: bps} — a shared cap for one multi-part package
    "custom_hosters": [],  # extra hoster domains the registry treats as file hosts (admin; #175)
    "categories": [],  # [{name, save_path}] — "" = <download_dir>/<name>
    "rss_feeds": [],  # [{id,url,enabled,pattern,exclude,category,destination,interval_minutes}]
    "debrid": {
        "provider": "",  # torrent slot: "" | realdebrid | alldebrid | torbox
        "link_provider": "",  # hoster-link slot: "" | alldebrid | tb7
        "realdebrid_api_token": "",
        "alldebrid_api_key": "",
        "torbox_api_key": "",
        "tb7_username": "",
        "tb7_password": "",
        "nzbgeek_api_key": "",
        "nzbgeek_rate_limit": "",
        "dognzb_api_key": "",
        "dognzb_rate_limit": "",
        "usenet_crawler_api_key": "",
        "usenet_crawler_rate_limit": "",
        "nzb_custom_api_key": "",
        "nzb_custom_base_url": "",
        "nzb_custom_rate_limit": "",
    },
    "nntp": {
        "servers": [],
    },
}


def _migrate_config(from_version: int, to_version: int, data: dict) -> dict:
    """v1 → v2: fold the legacy single `watch_folder` into `watch_folders`.

    The rename used to happen on every read (a silent in-memory patch); doing it
    once, here, means the file on disk actually converges and the reader stays a
    plain merge (TODO.md P2-09).
    """
    if from_version < 2:
        legacy = str(data.pop("watch_folder", "") or "").strip()
        folders = data.get("watch_folders")
        folders = folders if isinstance(folders, list) else []
        if legacy:
            expanded = os.path.abspath(os.path.expanduser(legacy))
            if not any(isinstance(e, dict) and e.get("folder") == expanded for e in folders):
                folders = [e for e in folders if isinstance(e, dict) and e.get("folder")]
                folders.insert(0, {"name": "Default", "folder": expanded, "destination": ""})
        data["watch_folders"] = folders
    if from_version < 3:
        data.setdefault("schedule", json.loads(json.dumps(DEFAULT_CONFIG["schedule"])))
        data.setdefault("speed_limit", json.loads(json.dumps(DEFAULT_CONFIG["speed_limit"])))
    if from_version < 4:
        data.setdefault("categories", [])
    if from_version < 5:
        data.setdefault("rss_feeds", [])
    if from_version < 6:
        data.setdefault("auto_retry", True)
        data.setdefault("retry_max", 3)
        data.setdefault("retry_delay", 60)
        data.setdefault("duplicate_policy", "rename")
    if from_version < 7:
        data.setdefault("auto_extract", True)
        data.setdefault("auto_extract_delete", True)
    if from_version < 8:
        data.setdefault("package_limits", {})
    if from_version < 9:
        # Two independent provider slots: AllDebrid used to be the only
        # hoster-link provider, so keep its previous routing behaviour.
        db = data.get("debrid")
        db = dict(db) if isinstance(db, dict) else {}
        db.setdefault("link_provider", "alldebrid" if db.get("provider") == "alldebrid" else "")
        db.setdefault("tb7_username", "")
        db.setdefault("tb7_password", "")
        data["debrid"] = db
    if from_version < 10:
        data.setdefault("nntp", {"servers": []})
    return data


# Fields that belong to the NAS-wide engine and may only be changed by an
# admin. Everything else is stored in the caller's per-user slice.
ENGINE_FIELDS = (
    "max_concurrent",
    "auto_download_debrid",
    "auto_retry",
    "retry_max",
    "retry_delay",
    "schedule",
    "speed_limit",
    "package_limits",
    "custom_hosters",
    "debrid",
    "nntp",
    "qb_api_key",
    "auto_cleanup_fake_torrent",
)
USER_FIELDS = (
    "download_dir",
    "categories",
    "watch_enabled",
    "watch_folders",
    "rss_feeds",
    "duplicate_policy",
    "auto_extract",
    "auto_extract_delete",
)


def _default_download_dir() -> str:
    """<user home>/Downloads — inside the account's own path scope."""
    home = path_scope.home_dir(user_data.current_username()) or str(Path.home())
    return str(Path(home) / "Downloads")


# Accounts that already stored the one-time extraction-default migration.
_EXTRACT_DEFAULTS_MIGRATED: set[str] = set()
_EXTRACT_DEFAULTS_FAILED: set[str] = set()


def _persist_extract_defaults(username: str) -> None:
    """Persist the one-time switch to extract-and-remove for an account."""
    if username in _EXTRACT_DEFAULTS_MIGRATED or username in _EXTRACT_DEFAULTS_FAILED:
        return

    def _apply(data):
        if not isinstance(data, dict):
            data = {}
        elif data.get("_extract_defaults_v2") is True:
            # A concurrent Settings save already recorded the user's choice.
            return data
        data["auto_extract"] = True
        data["auto_extract_delete"] = True
        data["_extract_defaults_v2"] = True
        return data

    try:
        user_data.user_store("downloads.json").update(_apply)
    except Exception:  # noqa: BLE001 — a read-only slice must not break downloads
        _EXTRACT_DEFAULTS_FAILED.add(username)
        logger.error("Could not persist extraction defaults for %s", username, exc_info=True)
    else:
        _EXTRACT_DEFAULTS_MIGRATED.add(username)
        logger.info("Enabled archive extraction + source removal by default for %s", username)


_CONFIG_STORE = json_store.get(CONFIG_FILE, version=10, migrate=_migrate_config)


def parse_hhmm(value) -> Optional[int]:
    """'HH:MM' → minutes since midnight, or None when malformed."""
    try:
        hour, minute = str(value).split(":", 1)
        hour, minute = int(hour), int(minute)
    except (ValueError, AttributeError):
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def default_debrid() -> dict:
    return json.loads(json.dumps(DEFAULT_CONFIG["debrid"]))


def _norm_seeding(raw: dict) -> dict:
    """Normalized seeding-limit defaults from a raw category dict (#500).

    Returns only the keys that carry a usable value — ``max_ratio`` (share
    ratio > 0), ``max_seed_minutes`` (minutes > 0, capped at 30 days) and
    ``seed_action`` ("pause" | "remove"). An empty dict means "no limits".
    """
    out: dict = {}
    raw_ratio = raw.get("max_ratio")
    ratio: float | None = None
    if raw_ratio is not None:
        try:
            ratio = float(raw_ratio)
        except (TypeError, ValueError):
            ratio = None
    if ratio is not None and ratio > 0:
        out["max_ratio"] = round(ratio, 4)
    raw_minutes = raw.get("max_seed_minutes")
    minutes: int | None = None
    if raw_minutes is not None:
        try:
            minutes = int(raw_minutes)
        except (TypeError, ValueError):
            minutes = None
    if minutes is not None and minutes > 0:
        out["max_seed_minutes"] = min(minutes, 30 * 24 * 60)
    action = str(raw.get("seed_action") or "").strip().lower()
    if action in ("pause", "remove"):
        out["seed_action"] = action
    return out


# Post-download organization (#502): a category may carry an optional
# ``name_pattern`` applied once when a task completes (DSM/QTS Download
# Station-style post-download processing). The pattern is one file-name
# segment — never a path — rendered with the documented placeholders.
NAME_PATTERN_PLACEHOLDERS = ("{name}", "{ext}", "{category}", "{date}")


def norm_name_pattern(raw) -> str:
    """Validate a category ``name_pattern`` (#502). Returns "" when unset;
    raises ValueError with a user-facing message on anything unsafe — the
    pattern must stay a single file-name segment and may only use the
    documented placeholders. The config endpoint turns this into a 400; the
    tolerant normalizer (:func:`norm_categories`) drops invalid values.
    """
    pattern = str(raw or "").strip()[:256]
    if not pattern:
        return ""
    if any(ord(c) < 32 for c in pattern):
        raise ValueError("name_pattern must not contain control characters")
    if "/" in pattern or "\\" in pattern:
        raise ValueError("name_pattern must be a single file name — path separators are not allowed")
    if ".." in pattern:
        raise ValueError("name_pattern must not contain '..'")
    for ph in set(re.findall(r"\{[^{}]*\}", pattern)):
        if ph not in NAME_PATTERN_PLACEHOLDERS:
            raise ValueError(f"unsupported placeholder {ph} — allowed: {', '.join(NAME_PATTERN_PLACEHOLDERS)}")
    return pattern


def _norm_name_pattern_tolerant(raw) -> str:
    """Tolerant variant for stored/legacy data: invalid patterns drop to ""."""
    try:
        return norm_name_pattern(raw)
    except ValueError:
        return ""


def render_name_pattern(pattern: str, *, name: str = "", ext: str = "", category: str = "", when=None) -> str:
    """Render a validated ``name_pattern`` into one safe file-name segment (#502).
    Returns "" when the result is empty/unsafe so the caller skips the rename.
    Defensively re-sanitizes even though config-time validation already rejects
    separators — a rendered name must never escape its destination directory.
    """
    if not pattern:
        return ""
    out = (
        str(pattern)
        .replace("{name}", str(name))
        .replace("{ext}", str(ext).lstrip("."))
        .replace("{category}", str(category))
        .replace("{date}", (when or datetime.now()).strftime("%Y-%m-%d"))
    )
    out = os.path.basename(out.replace("\\", "/"))
    out = re.sub(r"[\x00-\x1f]", "", out).strip()
    if out in ("", ".", ".."):
        return ""
    return out[:255]


def norm_categories(raw) -> list:
    """Normalize the category list: unique names, bounded length, string paths.

    Optional seeding-limit defaults (#500) ride along per category — see
    ``_norm_seeding``; new tasks created in the category inherit them. An
    optional ``name_pattern`` (#502) rides along too; invalid values are
    dropped here (the config endpoint rejects them with a 400 up front). A
    plain ``{name, save_path}`` entry stays untouched when no limits are set.
    """
    out: list[dict] = []
    seen: set = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:64]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        entry = {"name": name, "save_path": str(item.get("save_path") or "").strip()[:4096]}
        seeding = _norm_seeding(item)
        if seeding:
            entry.update(seeding)
        pattern = _norm_name_pattern_tolerant(item.get("name_pattern"))
        if pattern:
            entry["name_pattern"] = pattern
        out.append(entry)
        if len(out) >= 50:
            break
    return out


def category_seeding(cfg: dict, name: str) -> dict:
    """Seeding-limit defaults for a category (#500) — ``{}`` when unknown/unset.

    New tasks created in ``name`` inherit these (explicit per-task values win);
    the download worker enforces them once the transfer completes.
    """
    name = str(name or "").strip().lower()
    if not name:
        return {}
    for cat in cfg.get("categories") or []:
        if not isinstance(cat, dict):
            continue
        if str(cat.get("name") or "").strip().lower() == name:
            return _norm_seeding(cat)
    return {}


def category_name_pattern(cfg: dict, name: str) -> str:
    """Post-download name pattern for a category (#502) — "" when unknown/unset.
    Applied once when a task in the category completes; never re-applied to
    tasks that already finished.
    """
    wanted = str(name or "").strip().lower()
    if not wanted:
        return ""
    for cat in cfg.get("categories") or []:
        if not isinstance(cat, dict):
            continue
        if str(cat.get("name") or "").strip().lower() == wanted:
            return _norm_name_pattern_tolerant(cat.get("name_pattern"))
    return ""


def category_target(cfg: dict, name: str) -> str:
    """Destination directory for a category ("" when the name is unknown).

    An explicit ``save_path`` wins (absolute, ``~`` or relative to the download
    dir). A blank one means ``<download_dir>/<name>`` — the same convention the
    Download Manager settings editor documents — so a category picked in the
    browser extension or the qBittorrent shim lands in its own subfolder even
    when the user only typed a name.
    """
    wanted = str(name or "").strip().lower()
    if not wanted:
        return ""
    for cat in cfg.get("categories") or []:
        if str(cat.get("name") or "").lower() != wanted:
            continue
        path = str(cat.get("save_path") or "").strip()
        if not path:
            # qBittorrent-style category path: sanitize the name to one segment
            # so ".." or a slash cannot escape <download_dir>.
            safe = os.path.basename(str(cat.get("name") or "").strip().replace("\\", "/"))
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe).strip("._")
            if not safe:
                return ""
            return path_scope.sanitize(os.path.join(cfg["download_dir"], safe))
        if os.path.isabs(path) or path.startswith("~"):
            return path_scope.sanitize(path)
        return path_scope.sanitize(os.path.join(cfg["download_dir"], path))
    return ""


def upsert_category(name: str, save_path: str = "", view: "str | None" = None) -> list:
    """Create/replace a category (used by the qBittorrent shim).

    ``view`` writes into another identity's slice — the *arr API key is not an
    account, so its categories belong to the account that maintains the queue.
    """
    if view and view != user_data.current_username():
        with path_scope.system_scope(view):
            return upsert_category(name, save_path)
    cfg = load_config()
    cats = [c for c in (cfg.get("categories") or []) if str(c.get("name") or "").lower() != str(name).strip().lower()]
    cats.append({"name": name, "save_path": save_path})
    cfg["categories"] = norm_categories(cats)
    save_config(cfg)
    return cfg["categories"]


def remove_category(name: str, view: "str | None" = None) -> list:
    if view and view != user_data.current_username():
        with path_scope.system_scope(view):
            return remove_category(name)
    cfg = load_config()
    cfg["categories"] = [
        c for c in (cfg.get("categories") or []) if str(c.get("name") or "").lower() != str(name).strip().lower()
    ]
    save_config(cfg)
    return cfg["categories"]


def norm_rss_feeds(raw) -> list:
    """Normalize RSS rules: http(s) URLs only, unique ids, bounded intervals."""
    out: list[dict] = []
    seen: set = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()[:4096]
        if not url.lower().startswith(("http://", "https://")):
            continue
        feed_id = str(item.get("id") or "").strip()[:40] or f"rss{len(out) + 1}"
        if feed_id in seen:
            continue
        seen.add(feed_id)
        try:
            interval = max(5, min(1440, int(item.get("interval_minutes") or 15)))
        except (TypeError, ValueError):
            interval = 15
        try:
            cooldown = max(0, min(1440, int(item.get("cooldown_minutes") or 0)))
        except (TypeError, ValueError):
            cooldown = 0
        quality_profile = item.get("quality_profile") or []
        if isinstance(quality_profile, list):
            quality_profile = [str(q).strip().lower() for q in quality_profile if str(q).strip()]
        else:
            quality_profile = []
        episode_regex = str(item.get("episode_regex") or "").strip()[:512]
        out.append(
            {
                "id": feed_id,
                "url": url,
                "enabled": bool(item.get("enabled")),
                "pattern": str(item.get("pattern") or "").strip()[:512],
                "exclude": str(item.get("exclude") or "").strip()[:512],
                "category": str(item.get("category") or "").strip()[:64],
                "destination": str(item.get("destination") or "").strip()[:4096],
                "interval_minutes": interval,
                "cooldown_minutes": cooldown,
                "quality_profile": quality_profile,
                "episode_regex": episode_regex,
            }
        )
        if len(out) >= 20:
            break
    return out


def norm_watch_entry(e) -> Optional[dict]:
    """Normalize one watch-folder entry; None when it is not a usable dict."""
    if not isinstance(e, dict):
        return None
    name = str(e.get("name") or "").strip()[:40] or "Watch"
    folder = str(e.get("folder") or "").strip()
    dest = str(e.get("destination") or "").strip()
    return {
        "name": name,
        "folder": os.path.abspath(os.path.expanduser(folder)) if folder else "",
        "destination": os.path.abspath(os.path.expanduser(dest)) if dest else "",
    }


def norm_watch_folders(cfg: dict) -> None:
    """Normalize cfg["watch_folders"] in place; migrate the legacy single watch_folder."""
    raw = cfg.get("watch_folders")
    entries = [e for e in (norm_watch_entry(x) for x in (raw if isinstance(raw, list) else [])) if e]
    legacy = str(cfg.get("watch_folder") or "").strip()
    if legacy:
        lp = os.path.abspath(os.path.expanduser(legacy))
        if not any(e["folder"] == lp for e in entries):
            # Legacy value wins over empty placeholder rows.
            entries = [e for e in entries if e["folder"]]
            entries.insert(0, {"name": "Default", "folder": lp, "destination": ""})
    cfg["watch_folders"] = (entries or [{"name": "Default", "folder": "", "destination": ""}])[:8]


CUSTOM_HOSTERS_MAX = 200


def norm_custom_hosters(raw) -> list:
    """Normalize `custom_hosters`: unique, validated domains, bounded length (#175).

    An admin-added hoster domain complements the dynamic provider registry; a
    malformed entry is dropped rather than stored so it can never poison routing.
    """
    out: list = []
    seen: set = set()
    for item in raw if isinstance(raw, list) else []:
        host = str(item or "").strip().lower().lstrip(".")
        if not host or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}", host):
            continue
        if host in seen:
            continue
        seen.add(host)
        out.append(host)
        if len(out) >= CUSTOM_HOSTERS_MAX:
            break
    return out


PACKAGE_LIMIT_MAX = 10 * 1000 * 1000 * 1000  # 10 Gbit/s is "effectively unlimited"
PACKAGE_LIMIT_ENTRIES = 50


def norm_package_limits(raw) -> dict:
    """Normalize `package_limits`: {12-hex package_key: bytes/s}, bounded.

    An entry with a 0/negative/absurd value is dropped instead of storing a
    no-op — the key only exists while a limit is actually in force.
    """
    out: dict = {}
    for key, value in raw.items() if isinstance(raw, dict) else []:
        name = str(key or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{6,32}", name):
            continue
        try:
            bps = int(value or 0)
        except (TypeError, ValueError):
            continue
        if bps <= 0:
            continue
        out[name] = min(PACKAGE_LIMIT_MAX, bps)
        if len(out) >= PACKAGE_LIMIT_ENTRIES:
            break
    return out


def load_config(view: "str | None" = None) -> dict:
    """Merged download config for the calling identity.

    ``view`` reads the config as another identity. The qBittorrent shim needs
    it: Radarr/Sonarr authenticate with a NAS-wide API key, and that key is
    **not** a real account, so the per-user default would be a phantom
    ``/home/<key-id>/Downloads`` instead of the folder the admin configured in
    Download Station.
    """
    if not view or view == user_data.current_username():
        return _load_config()
    with path_scope.system_scope(view):
        # Explicit result variable: system_scope.__exit__ is typed `bool`, so
        # pyright treats the with-block as possibly falling through.
        scoped = _load_config()
    return scoped


def _load_config() -> dict:
    try:
        # json_store gives us quarantine-on-corruption, the migration and the
        # downgrade guard; it never raises for a missing/damaged file.
        global_data = _CONFIG_STORE.load()
        if not isinstance(global_data, dict):
            global_data = {}
        username = user_data.current_username()
        if username == "system":
            # Background engine: use the legacy/global view (engine + its own
            # former user fields) so the pump and workers keep running.
            user_slice = global_data
        else:
            raw = user_data.user_store("downloads.json").load()
            user_slice = raw if isinstance(raw, dict) else {}
        # Keys starting with `_` are internal migration markers, never config.
        visible_slice = {k: v for k, v in user_slice.items() if not str(k).startswith("_")}
        merged = {
            **DEFAULT_CONFIG,
            **{k: v for k, v in global_data.items() if k in ENGINE_FIELDS or username == "system"},
            **visible_slice,
        }
        if not global_data and not user_slice:
            # First boot (no config yet) is normal, not a warning: this function
            # is called on every engine tick and by several endpoints.
            return json.loads(json.dumps(DEFAULT_CONFIG))
        if username != "system" and user_slice.get("_extract_defaults_v2") is not True:
            # One-time default change: archives unpack themselves and the source
            # volumes are removed. Persist a marker so a later explicit "off" in
            # Settings is respected instead of being re-enabled on every read.
            merged["auto_extract"] = True
            merged["auto_extract_delete"] = True
            _persist_extract_defaults(username)
        if username != "system" and "download_dir" not in user_slice:
            merged["download_dir"] = _default_download_dir()
        merged["max_concurrent"] = max(1, min(16, int(merged.get("max_concurrent", 3))))
        merged["download_dir"] = os.path.abspath(
            os.path.expanduser(str(merged.get("download_dir", DEFAULT_CONFIG["download_dir"])))
        )
        if not isinstance(merged.get("auto_download_debrid"), bool):
            merged["auto_download_debrid"] = True
        if not isinstance(merged.get("auto_retry"), bool):
            merged["auto_retry"] = True
        try:
            merged["retry_max"] = max(0, min(10, int(merged.get("retry_max", 3))))
        except (TypeError, ValueError):
            merged["retry_max"] = 3
        try:
            merged["retry_delay"] = max(10, min(3600, int(merged.get("retry_delay", 60))))
        except (TypeError, ValueError):
            merged["retry_delay"] = 60
        if merged.get("duplicate_policy") not in ("rename", "skip", "overwrite"):
            merged["duplicate_policy"] = "rename"
        for flag in ("auto_extract", "auto_extract_delete", "auto_cleanup_fake_torrent"):
            if not isinstance(merged.get(flag), bool):
                merged[flag] = bool(DEFAULT_CONFIG[flag])
        for key in ("schedule", "speed_limit"):
            raw = merged.get(key)
            merged[key] = {**DEFAULT_CONFIG[key], **(raw if isinstance(raw, dict) else {})}
        sched = merged["schedule"]
        sched["enabled"] = bool(sched.get("enabled"))
        for edge in ("start", "end"):
            value = str(sched.get(edge) or DEFAULT_CONFIG["schedule"][edge])
            sched[edge] = value if parse_hhmm(value) is not None else DEFAULT_CONFIG["schedule"][edge]
        limit = merged["speed_limit"]
        for edge in ("global_bps", "per_task_bps"):
            try:
                limit[edge] = max(0, int(limit.get(edge) or 0))
            except (TypeError, ValueError):
                limit[edge] = 0
        merged["categories"] = norm_categories(merged.get("categories"))
        merged["custom_hosters"] = norm_custom_hosters(merged.get("custom_hosters"))
        merged["rss_feeds"] = norm_rss_feeds(merged.get("rss_feeds"))
        merged["package_limits"] = norm_package_limits(merged.get("package_limits"))
        db = default_debrid()
        user_db = merged.get("debrid") or {}
        if isinstance(user_db, dict):
            for k in db:
                v = user_db.get(k)
                if isinstance(v, str):
                    db[k] = v.strip()
        merged["debrid"] = db
        norm_watch_folders(merged)
        return merged
    except (FileNotFoundError, ValueError, TypeError, OSError) as exc:
        logger.warning("Download config unreadable (%s) — using defaults", exc)
        return json.loads(json.dumps(DEFAULT_CONFIG))


def global_config() -> dict:
    """The raw global (NAS-wide) download config document.

    Lightweight reader for services that only need engine-level values (debrid
    credentials, ``custom_hosters``) without the per-user merge or the migration
    side effects of :func:`load_config`. Returns {} when unreadable.
    """
    try:
        data = _CONFIG_STORE.load()
    except Exception:  # noqa: BLE001 — an unreadable config simply reads as empty
        logger.error("Could not read the global download config", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def custom_hosters() -> list:
    """Admin-configured extra hoster domains (global engine field; #175)."""
    return norm_custom_hosters(global_config().get("custom_hosters"))


def qb_get_api_key() -> str:
    """Return the global qBittorrent API key, generating one on first use."""

    def _ensure_key(data):
        if not isinstance(data, dict):
            return ""  # degenerate store — never write over it
        key = str(data.get("qb_api_key") or "").strip()
        if not key:
            key = "ethos_" + secrets.token_hex(24)
            data["qb_api_key"] = key
            logger.info("Generated new qBittorrent API key")
        return key

    return _CONFIG_STORE.update(_ensure_key)


def active_debrid(cfg: dict) -> tuple:
    """Return (provider_name, primary_secret) for the torrent/debrid slot."""
    name, creds = torrent_provider(cfg)
    if not name:
        return "", ""
    return name, primary_secret(name, creds)


def active_link_provider(cfg: dict) -> tuple:
    """Return (provider_name, credentials) for the hoster-link slot."""
    return link_provider(cfg)


def credentials_for(cfg: dict, provider: str) -> dict:
    """Credential values for any provider id, read from the config."""
    return provider_credentials(cfg, provider)


def save_config(cfg: dict) -> None:
    """Persist engine fields globally and the caller's slice per user.

    The `system` identity keeps the legacy behaviour: the whole config is the
    global document (the background engine and the config unit tests use it).
    """
    username = user_data.current_username()
    global_data = _CONFIG_STORE.load()
    global_data = global_data if isinstance(global_data, dict) else {}
    if username == "system":
        global_data.update(cfg)
        _CONFIG_STORE.save(global_data)
        return
    for field in ENGINE_FIELDS:
        if field in cfg:
            global_data[field] = cfg[field]
    _CONFIG_STORE.save(global_data)
    store = user_data.user_store("downloads.json")
    existing = store.load()
    existing = existing if isinstance(existing, dict) else {}
    existing.update({k: cfg[k] for k in USER_FIELDS if k in cfg})
    # A saved config records the caller's choice; the one-time default migration
    # must not re-enable extraction behind their back.
    existing["_extract_defaults_v2"] = True
    store.save(existing)
