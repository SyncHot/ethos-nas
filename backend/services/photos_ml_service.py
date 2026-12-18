"""Photos ML — loopback client for the ``ethos-photos-ml`` engine package.

The engine (face clustering + tag suggestions) is a ``runtime: venv`` package;
the core never imports it — it talks HTTP to its loopback port through
``services/package_client.py`` (issue #157). This module owns:

- the raw cluster fetch (``GET /clusters``),
- per-user persistence of user-given cluster names (``faces.json``,
  ``json_store`` v1 in the caller's user directory),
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
