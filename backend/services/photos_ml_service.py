"""Photos ML — loopback client for the ``ethos-photos-ml`` engine package.

The engine (face clustering + tag suggestions) is a ``runtime: venv`` package;
the core never imports it — it talks HTTP to its loopback port through
``services/package_client.py`` (issue #157). This module owns:

- the raw cluster fetch (``GET /clusters``), AI tag suggestions (``GET /tags``)
  and per-photo sharpness scores (``GET /sharpness``, #177),
- per-user persistence of tag suggestions (``tags.json``) and user-given
  cluster names (``faces.json``) — ``json_store`` v1 in the caller's user dir,
- core-side name matching: engine cluster ids are positional per scan and NOT
  stable across rescans, so a name is bound to the cluster's **member set** —
  a future detection group that shares at least one photo with a named cluster
  inherits that name (best overlap wins; tie → most recently named).

Privacy: the engine only ever sees explicit paths and this module never sends
anything; the caller (gallery router) filters private/encrypted/out-of-scope
members BEFORE clusters are returned or names are stored, so no private path
is persisted here either.
"""

import logging
import time
import urllib.parse
from typing import Any, Optional

from backend.services import package_client, user_data

logger = logging.getLogger("ethos-nas.services.photos_ml_service")

PKG_ID = "ethos-photos-ml"

# Engine calls are loopback and fast; a stuck engine must not hang a request.
ENGINE_TIMEOUT = 15

NAME_MAX_LEN = 60


class UnknownCluster(Exception):
    """The engine answered but has no cluster with the requested id."""


def _as_float(value: Any) -> float:
    """Best-effort epoch seconds; a corrupt store value must not raise."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# ── engine (loopback) ───────────────────────────────────────────────────────


def fetch_clusters() -> list:
    """Raw face clusters from the engine.

    Raises ``package_client.PackageUnavailable`` / ``PackageCallError`` —
    callers degrade gracefully (empty faces + logged error), never crash.
    """
    data = package_client.get_json(PKG_ID, "/clusters", timeout=ENGINE_TIMEOUT)
    clusters = data.get("clusters") if isinstance(data, dict) else None
    if not isinstance(clusters, list):
        raise package_client.PackageCallError("Engine /clusters returned an unusable payload")
    out = []
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        members = [str(m) for m in (cluster.get("members") or []) if isinstance(m, str)]
        out.append(
            {
                "id": cluster.get("id"),
                "representative": str(cluster.get("representative") or ""),
                "size": cluster.get("size") or len(members),
                "faces": cluster.get("faces") or 0,
                "members": members,
            }
        )
    return out


# ── AI tag suggestions (engine /tags + per-user tags.json cache) — #159 ─────

TAG_MAX = 12  # suggestions kept per photo (the engine already caps its top-K)
TAG_CACHE_MAX = 5000  # per-user cache entries — the store is bounded, never unbounded


def fetch_tags(path: str) -> dict:
    """AI tag suggestions for one photo from the engine.

    Returns ``{path, tags, cached, computed_at}``. Raises
    ``package_client.PackageUnavailable`` / ``PackageCallError`` — callers
    degrade gracefully (503), never crash.
    """
    # NB: the query param is `path`, so it cannot go through get_json(**query)
    # without colliding with that function's own positional `path` argument.
    query = urllib.parse.urlencode({"path": path})
    data = package_client.get_json(PKG_ID, f"/tags?{query}", timeout=ENGINE_TIMEOUT)
    if not isinstance(data, dict) or not isinstance(data.get("tags"), list):
        raise package_client.PackageCallError("Engine /tags returned an unusable payload")
    tags = [str(t).strip().lower() for t in data["tags"] if isinstance(t, str)]
    tags = [t for t in tags if t][:TAG_MAX]
    return {
        "path": str(data.get("path") or path),
        "tags": tags,
        "cached": bool(data.get("cached")),
        "computed_at": _as_float(data.get("computed_at")),
    }


# ── per-photo sharpness (engine /sharpness) — #177 ──────────────────────────


def fetch_sharpness(path: str) -> dict:
    """Sharpness score for one photo from the engine (Laplacian variance).

    Returns ``{path, sharpness, blurry, computed_at}`` — `sharpness` is the
    numeric score the gallery index persists; `blurry` is the engine's own
    threshold verdict (kept in the contract for future refinement). Raises
    ``package_client.PackageUnavailable`` / ``PackageCallError`` — callers
    degrade gracefully (skip/abort the analysis pass), never crash.
    """
    # NB: same as fetch_tags — the query param is `path`, which collides with
    # get_json's own positional argument, so the query is built by hand.
    query = urllib.parse.urlencode({"path": path})
    data = package_client.get_json(PKG_ID, f"/sharpness?{query}", timeout=ENGINE_TIMEOUT)
    if not isinstance(data, dict) or data.get("sharpness") is None:
        raise package_client.PackageCallError("Engine /sharpness returned an unusable payload")
    try:
        sharpness = float(data["sharpness"])
    except (TypeError, ValueError):
        raise package_client.PackageCallError("Engine /sharpness score is not a number") from None
    return {
        "path": str(data.get("path") or path),
        "sharpness": sharpness,
        "blurry": bool(data.get("blurry")),
        "computed_at": _as_float(data.get("computed_at")),
    }


# ── engine job status (GET /status) — #405 ─────────────────────────────────


def fetch_status() -> dict:
    """Engine job/state snapshot from ``GET /status``.

    Returns ``{state, processed, total, images, tagged_images, last_run_at,
    last_error}`` — ``state`` is the face-scan job state (``idle``/``scanning``).
    Raises ``package_client.PackageUnavailable`` / ``PackageCallError`` —
    callers degrade gracefully (503 / unavailable), never crash.
    """
    data = package_client.get_json(PKG_ID, "/status", timeout=ENGINE_TIMEOUT)
    if not isinstance(data, dict):
        raise package_client.PackageCallError("Engine /status returned an unusable payload")

    def _count(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    return {
        "state": str(data.get("state") or ""),
        "processed": _count(data.get("processed")),
        "total": _count(data.get("total")),
        "images": _count(data.get("images")),
        "tagged_images": _count(data.get("tagged_images")),
        "last_run_at": _as_float(data.get("last_run_at")),
        "last_error": str(data.get("last_error") or ""),
    }


# ── feeding the engine (POST /scan, /tag-scan) — #381 ───────────────────────

# Engine contract: a scan request carries at most this many paths per call;
# larger libraries are fed in chunks by the caller (gallery_ml.feed_engine).
PHOTOS_ML_MAX_PATHS = 20000


def _push(route: str, paths: list) -> int:
    """POST a path batch to the engine; returns the accepted count.

    Raises ``package_client.PackageUnavailable`` / ``PackageCallError`` (a busy
    engine answers 409) — callers degrade gracefully (logged, rescan still
    succeeds), never crash.
    """
    data = package_client.post_json(PKG_ID, route, {"paths": [str(p) for p in paths]}, timeout=ENGINE_TIMEOUT)
    accepted = data.get("accepted") if isinstance(data, dict) else None
    if not isinstance(accepted, int):
        raise package_client.PackageCallError(f"Engine {route} returned an unusable payload")
    return accepted


def push_scan(paths: list) -> int:
    """Feed photo paths to the engine's face-clustering scan (POST /scan).

    The engine answers ``202 {"accepted": N}`` and processes incrementally
    (mtime+size state), so re-feeding unchanged paths is cheap. Returns the
    number of paths the engine accepted.
    """
    return _push("/scan", paths)


def push_tag_scan(paths: list) -> int:
    """Feed photo paths to the engine's tag-suggestion job (POST /tag-scan)."""
    return _push("/tag-scan", paths)


def _tag_store(username: str):
    return user_data.user_store("tags.json", dict, version=1, username=user_data.safe_username(username))


def load_tag_cache(username: str) -> dict:
    """Cached suggestions per photo: ``{path: {tags, computed_at, key}}``.

    A corrupt/unreadable store yields ``{}`` (json_store quarantines and logs).
    """
    data = _tag_store(username).load()
    entries = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    out = {}
    for path, entry in entries.items():
        if not isinstance(path, str) or not path or not isinstance(entry, dict):
            continue
        tags = [str(t).strip().lower() for t in (entry.get("tags") or []) if isinstance(t, str) and t.strip()]
        out[path] = {
            "tags": tags[:TAG_MAX],
            "computed_at": _as_float(entry.get("computed_at")),
            "key": str(entry.get("key") or ""),
        }
    return out


def cache_tags(username: str, path: str, tags: list, computed_at: Optional[float] = None, key: str = "") -> None:
    """Persist one photo's suggestions; evict oldest entries beyond TAG_CACHE_MAX.

    `key` is the file fingerprint (size:mtime) the caller stamped the result
    with — a changed file invalidates the entry instead of serving stale tags.
    """
    store = _tag_store(username)
    clean = [str(t).strip().lower() for t in (tags or []) if isinstance(t, str) and str(t).strip()][:TAG_MAX]

    def _put(data):
        if not isinstance(data, dict):
            return  # degenerate store — never write over it
        entries = data.get("paths")
        if not isinstance(entries, dict):
            entries = {}
        entries[str(path)] = {"tags": clean, "computed_at": computed_at or time.time(), "key": str(key or "")}
        if len(entries) > TAG_CACHE_MAX:
            # bounded store: drop the least recently computed entries first
            ordered = sorted(entries.items(), key=lambda kv: _as_float(kv[1].get("computed_at")), reverse=True)
            entries = dict(ordered[:TAG_CACHE_MAX])
        data["paths"] = entries
        data["version"] = 1

    store.update(_put)


def tagged_paths(username: str, tag: str) -> set:
    """Paths whose cached suggestions contain `tag` (case-insensitive exact match)."""
    needle = str(tag or "").strip().lower()
    if not needle:
        return set()
    return {path for path, entry in load_tag_cache(username).items() if needle in entry["tags"]}


# ── per-user name store (faces.json) ────────────────────────────────────────


def _store(username: str):
    return user_data.user_store("faces.json", dict, version=1, username=user_data.safe_username(username))


def load_named(username: str) -> list:
    """Persisted name entries for one user: ``{name, members, representative, updated_at}``.

    A corrupt/unreadable store yields ``[]`` (json_store quarantines and logs).
    """
    data = _store(username).load()
    entries = data.get("named") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        members = [str(m) for m in (entry.get("members") or []) if isinstance(m, str)]
        if not name or not members:
            continue
        out.append(
            {
                "name": name,
                "members": members,
                "representative": str(entry.get("representative") or ""),
                "updated_at": _as_float(entry.get("updated_at")),
            }
        )
    return out


def save_named(username: str, entries: list) -> None:
    """Overwrite the whole named list for one user (atomic, locked)."""
    _store(username).save({"version": 1, "named": entries})


def upsert_name(username: str, name: str, members: list, representative: str) -> dict:
    """Name (or rename) the cluster identified by `members`.

    Replaces any existing entry that overlaps this member set — two names for
    the same person would only ever be a re-scan artefact. Returns the stored
    entry.
    """
    name = str(name or "").strip()[:NAME_MAX_LEN]
    member_set = {str(m) for m in members}
    entry = {"name": name, "members": sorted(member_set), "representative": representative, "updated_at": time.time()}
    entries = [e for e in load_named(username) if not (member_set & set(e["members"]))]
    entries.append(entry)
    save_named(username, entries)
    logger.info("Face cluster named %r (%d members)", name, len(member_set))
    return entry


def clear_name(username: str, members: list) -> bool:
    """Remove the name bound to `members` (empty name = un-name). True if one was removed."""
    member_set = {str(m) for m in members}
    entries = load_named(username)
    kept = [e for e in entries if not (member_set & set(e["members"]))]
    if len(kept) == len(entries):
        return False
    save_named(username, kept)
    logger.info("Face cluster name removed (%d members)", len(member_set))
    return True


# ── core-side merge ─────────────────────────────────────────────────────────


def match_name(members: list, named_entries: list) -> Optional[dict]:
    """The named entry that best matches a (re-)clustered member set.

    Cluster ids from the engine are positional and shift between scans, so the
    binding is content-based: the entry sharing the most photos wins (≥1 shared
    photo required; tie → most recently named). Returns None when nothing
    matches — the cluster then shows up unnamed.
    """
    member_set = {str(m) for m in members}
    best = None
    best_score = 0
    for entry in named_entries:
        score = len(member_set & set(entry["members"]))
        if score < 1:
            continue
        # more overlap wins; equal overlap → the more recently named entry
        if (score > best_score) or (
            score == best_score
            and best is not None
            and _as_float(entry.get("updated_at")) > _as_float(best.get("updated_at"))
        ):
            best = entry
            best_score = score
    return best
