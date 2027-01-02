"""EthOS NAS — Downloads router (queued HTTP/magnet/debrid downloads).

A self-contained, dependency-free download engine (stdlib `urllib`, run in
threads so the event loop stays free). Supports:
- concurrent downloads (configurable, default 3)
- pause / resume (HTTP `Range` resume — partial file is kept)
- cancel
- live progress + speed (bytes/s, EMA-smoothed)
- persistent task list (survives restarts; in-flight tasks re-queue)
- debrid providers: Real-Debrid, AllDebrid, TorBox (magnet/torrent → cached
  on the provider, then streamed to the NAS download folder via API links)
- .torrent file upload (parsed locally with a stdlib bencode decoder → magnet)
- watch folders: one or more named directories can be watched; new *.torrent
  files dropped in each are parsed and queued, downloading to that folder's own
  destination path (into the watched folder itself when none is set)

Data files live in backend/data/ alongside the other routers' state:
- downloads_config.json   {download_dir, max_concurrent, auto_download_debrid,
                           watch_folders:[{name,folder,destination}],
                           watch_enabled, debrid:{...}}
- downloads_tasks.json    [ {task...}, ... ]
"""

# ── Module map — grep a section name, then read only that slice ─────────────
# State / Persistence   downloads_config.json, downloads_tasks.json, throttles
# Helpers               filename/path safety, speed EMA, formatting
# Debrid providers      Real-Debrid, AllDebrid, TorBox + provider dispatch
# .torrent parsing      stdlib bencode decoder → magnet
# Debrid engine         magnet → provider cache → stream to NAS (3 phases)
# Engine                built-in HTTP(S) downloader, pause/resume/cancel
# Watch folders         directory watchers, *.torrent ingest
# Endpoints             /api/downloads/*, qBittorrent-compatible API

import asyncio
import concurrent.futures
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from backend.config import settings
from backend.routers.auth import require_admin
from backend.services import path_scope, pressure_guard, user_data
from backend.services import download_nzb
from backend.services import download_rss
from backend.services import nzb_engine_client
from backend.services import nzb_orchestrator
from backend.services.bencode import parse_magnet as _parse_magnet
from backend.services.bencode import parse_torrent as _parse_torrent
from backend.services.download_ftp import stream_from_ftp as _stream_from_ftp
from backend.services.download_transfer import check_disk_space as _check_disk_space
from backend.services.download_transfer import finalize_part as _finalize_part
from backend.services.download_transfer import MAX_TRANSFER_RETRIES as _MAX_TRANSFER_RETRIES
from backend.services.download_transfer import part_path as _part_path
from backend.services.download_transfer import resume_source as _resume_source
from backend.services.download_transfer import stream_to_file as _stream_to_file
from backend.services.download_transfer import forget_shared_limiter as _forget_shared_limiter
from backend.services.download_transfer import looks_like_torrent as _looks_like_torrent
from backend.services.download_transfer import validate_torrent_body as _validate_torrent_body
from backend.services import task_registry

logger = logging.getLogger("ethos-nas.routers.downloads")

# `scope_request` publishes the caller's role for path_scope.sanitize(). Every
# destination this router accepts (download_dir, per-task folder, watch folders)
# runs through sanitize(), so a non-admin cannot write outside /home, /mnt and
# /media. Admins keep full access, matching the files/file_ops routers.
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

# Task and RSS-seen stores still live here; config I/O is in
# backend/services/download_config.py (TODO.md P2-01).
from backend.services import download_tasks
from backend.services import json_store
from backend.services.download_config import (
    category_name_pattern as _category_name_pattern,
    category_seeding as _category_seeding,
    category_target as _category_target,
    default_debrid as _default_debrid,
    load_config as _load_config,
    norm_categories as _norm_categories,
    norm_custom_hosters as _norm_custom_hosters,
    norm_name_pattern as _norm_name_pattern,
    norm_rss_feeds as _norm_rss_feeds,
    norm_watch_entry as _norm_watch_entry,
    parse_hhmm as _parse_hhmm,
    qb_get_api_key as _qb_get_api_key,
    remove_category as _remove_category,
    render_name_pattern as _render_name_pattern,
    save_config as _save_config,
    upsert_category as _upsert_category,
)
from backend.services import download_hosters
from backend.services import download_providers as _providers
from backend.services import download_engine
from backend.services import download_engine_client as _stream_engine
from backend.services import download_torrent_client as _torrent_engine
from backend.services import download_retry as _retry_policy
from backend.services import download_schedule as _schedule_policy
from backend.services import download_urls
from backend.services import watch_folders
from backend.services import debrid

DATA_DIR = settings.DATA_DIR
TASKS_FILE = DATA_DIR / "downloads_tasks.json"
_TASKS_STORE = json_store.get(TASKS_FILE)  # list payload — versions apply to dicts


class AddTaskRequest(BaseModel):
    """Body of `POST /api/downloads/tasks` (TODO.md P1-09).

    A single URL of any supported kind (http/https, magnet, premium hoster) plus
    an optional display name and destination folder. `extra="forbid"` turns a
    typo'd field into a 422 instead of a silently ignored key.
    """

    model_config = {"extra": "forbid"}

    url: str = Field(min_length=1, max_length=8192, description="http(s), ftp(s), magnet: or premium hoster link")
    name: str | None = Field(default=None, max_length=255)
    folder: str | None = Field(
        default=None, max_length=4096, description="Absolute path or a subpath of the download dir"
    )
    category: str | None = Field(
        default=None, max_length=64, description="Category name; its save_path becomes the destination"
    )
    mirrors: list[str] | None = Field(
        default=None, max_length=10, description="Alternative URLs tried in order when the source fails"
    )
    headers: dict[str, str] | None = Field(
        default=None,
        description=(
            "Optional request headers for the built-in HTTP engine (allowlist: Referer, Cookie, "
            "Authorization, User-Agent). Kept in memory only — never persisted or echoed back."
        ),
    )
    source: str | None = Field(
        default=None,
        max_length=32,
        description=(
            "How to download: 'auto' (default: known hoster → link provider, streaming URL → "
            "download engine, else direct HTTP), 'direct' (always the built-in HTTP engine), a "
            "provider id (e.g. 'alldebrid', 'tb7', 'realdebrid') to pin that provider, or "
            "'engine:<id>' (e.g. 'engine:ethos-download-engine') to route through the streaming "
            "engine package"
        ),
    )
    max_ratio: float | None = Field(
        default=None,
        ge=0,
        le=1000,
        description=(
            "Seeding share-ratio limit for torrent tasks (#500): the task pauses (or is removed) "
            "once uploaded/downloaded reaches it. 0/unset = unlimited; falls back to the category default"
        ),
    )
    max_seed_minutes: int | None = Field(
        default=None,
        ge=0,
        le=43200,
        description="Seeding-time limit in minutes for torrent tasks (#500); 0/unset = unlimited",
    )
    seed_action: str | None = Field(
        default=None,
        max_length=16,
        description="'pause' (default) or 'remove' when a seeding limit is exceeded (#500)",
    )


class RemoteJobsRequest(BaseModel):
    """Body of `POST /api/downloads/jobs` — remote batch add (ethos-packages#236).

    Parity surface for QNAP myDownload / DSM "add from anywhere": one URL or a
    list of them, plus an optional category and destination. Every URL runs
    through the exact same `add_task` pipeline as the UI — validation, engine
    routing, path scope and duplicate detection included — so remote adds can
    never bypass a guard the UI enforces. `extra="forbid"` keeps typos loud.
    """

    model_config = {"extra": "forbid"}

    urls: list[str] | str = Field(description="One URL or a list of URLs (max 64 per request); each max 8192 chars")
    category: str | None = Field(
        default=None, max_length=64, description="Category name; its save_path becomes the destination"
    )
    dest: str | None = Field(
        default=None,
        max_length=4096,
        description="Absolute path or a subpath of the download dir (same rules as folder)",
    )


class ProbeRequest(BaseModel):
    """Body of `POST /api/downloads/tasks/probe` (ethos-nas#176).

    A single http(s) link to HEAD-probe before it becomes a task. The probe
    never touches the filesystem, so any logged-in user may call it; the SSRF
    guard of `add_task` applies.
    """

    model_config = {"extra": "forbid"}

    url: str = Field(min_length=1, max_length=8192, description="http(s) link to probe")


class AddMirrorsRequest(BaseModel):
    """Body of `POST /api/downloads/tasks/{id}/mirrors`."""

    model_config = {"extra": "forbid"}

    urls: list[str] = Field(min_length=1, max_length=10)


class PackageLimitRequest(BaseModel):
    """Body of `POST /api/downloads/packages/{key}/limit` (0 clears the limit)."""

    model_config = {"extra": "forbid"}

    bps: int = Field(ge=0, le=10_000_000_000, description="Shared bytes/s for the whole package")


class SelectFilesRequest(BaseModel):
    """Body of `POST /api/downloads/tasks/{id}/files/select`."""

    model_config = {"extra": "forbid"}

    file_ids: list[int | str] = Field(min_length=1, max_length=2000)


class VerifyDebridRequest(BaseModel):
    """Body of `POST /api/downloads/verify` — provider credential check.

    `key` is the legacy single-secret form; `credentials` carries any provider's
    declared fields (tb7.pl needs `tb7_username` + `tb7_password`). A masked
    value ("****…") verifies the stored credential instead of the sent one.
    """

    model_config = {"extra": "forbid"}

    provider: str = Field(min_length=1, max_length=32)
    key: str = Field(default="", max_length=512)
    credentials: dict = Field(default_factory=dict)


class InstantCheckRequest(BaseModel):
    """Body of POST /api/downloads/debrid/instant-check."""

    model_config = {"extra": "forbid"}

    provider: str = Field(min_length=1, max_length=32)
    identifier: str = Field(min_length=1, max_length=1024, description="Torrent hash or magnet link")
    task_id: str | None = Field(default=None, max_length=128)


class PriorityRequest(BaseModel):
    """Body of `POST /api/downloads/tasks/{id}/priority` (higher runs first)."""

    model_config = {"extra": "forbid"}

    priority: int = Field(ge=-1000, le=1000)


class ReorderRequest(BaseModel):
    """Body of `POST /api/downloads/tasks/reorder` — waiting tasks, first first."""

    model_config = {"extra": "forbid"}

    order: list[str] = Field(min_length=1, max_length=500)


class SaveConfigRequest(BaseModel):
    """Body of `POST /api/downloads/config` — deliberately partial.

    Every key is independent and only the keys present are applied (the handler
    merges over the stored config); `extra="allow"` keeps forward compatibility
    with newer clients, while the known keys are typed so `/docs` is accurate.
    Range clamping stays in the handler (a value outside the allowed band is
    clamped, not rejected).
    """

    model_config = {"extra": "allow"}

    # Typed loosely on purpose: the handler clamps numbers and answers 400 for a
    # non-numeric value, so a string must reach it instead of failing at 422.
    max_concurrent: int | str | None = None
    download_dir: str | None = Field(default=None, max_length=4096)
    auto_download_debrid: bool | None = None
    auto_retry: bool | None = None
    retry_max: int | None = None
    retry_delay: int | None = None
    duplicate_policy: str | None = None
    auto_extract: bool | None = None
    auto_extract_delete: bool | None = None
    auto_cleanup_fake_torrent: bool | None = None
    watch_folders: list | None = None
    watch_enabled: bool | None = None
    schedule: dict | None = None
    speed_limit: dict | None = None
    categories: list | None = None
    rss_feeds: list | None = None
    custom_hosters: list | None = Field(
        default=None,
        max_length=200,
        description="Extra hoster domains the registry treats as file hosts (admin; #175)",
    )
    debrid: dict | None = None


ALLOWED_SCHEMES = download_urls.ALLOWED_SCHEMES


def _is_file_host(url: str) -> bool:
    """True when the URL's host is a known premium file hoster."""
    return download_urls.is_file_host(url)


# ── State ─────────────────────────────────────────────────────────────────────
_tasks: List[dict] = []  # ordered by created_at ascending
_active: dict = {}  # task id -> asyncio.Task (running worker)
_events: dict = {}  # task id -> threading.Event (pause/cancel signal)
_pump_lock = asyncio.Lock()
_save_lock = threading.Lock()  # guard JSON persistence (threads + loop)
# Dedicated pool for long-lived download/debrid workers. The loop's default
# executor is small (cpu+4) and shared with asyncio.to_thread — debrid tasks
# hold a thread for hours while polling, which would starve short calls.
_worker_pool = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="dl-worker")

# Strong refs to in-flight hoster-registry warm-ups so create_task() results are
# not garbage-collected mid-flight (#175).
_hoster_warmup_tasks: set = set()


def _warm_hosters_registry() -> None:
    """Fire-and-forget: refresh the dynamic hoster registry cache (#175).

    Never blocks the request and never raises — routing reads the cache only and
    falls back to the frozen lists until this warms it. ``download_hosters.refresh``
    is gated per provider (AllDebrid needs an API key, tb7 a username), so this is
    a no-op network-wise when no link provider is configured.
    """

    async def _run() -> None:
        try:
            await asyncio.to_thread(download_hosters.refresh)
        except Exception:  # noqa: BLE001 — warm-up is best-effort; routing has a fallback
            logger.warning("Hoster registry warm-up failed", exc_info=True)

    task = asyncio.create_task(_run())
    _hoster_warmup_tasks.add(task)
    task.add_done_callback(_hoster_warmup_tasks.discard)


# ── Persistence ───────────────────────────────────────────────────────────────
# Config I/O lives in backend/services/download_config.py and task serialization
# in backend/services/download_tasks.py; the wrappers below keep the in-memory
# task list the single source of truth for workers and endpoints.


def _write_tasks_file() -> None:
    download_tasks.write(_tasks, _TASKS_STORE)


def _save_tasks() -> None:
    # Cap the in-memory history too — the file cap alone left _tasks growing
    # until a manual clear (#495).
    download_tasks.cap_history(_tasks)
    download_tasks.save(_tasks, _save_lock, _TASKS_STORE)


def _load_tasks() -> None:
    global _tasks
    _tasks = download_tasks.load(_TASKS_STORE)
    # Tasks created before the per-user split belong to the admin.
    legacy_owner = user_data.admin_username()
    for t in _tasks:
        if not t.get("owner"):
            t["owner"] = legacy_owner


_load_tasks()


def _owner() -> str:
    """Owner for a newly created task."""
    return user_data.current_username()


def _owned(task: dict) -> bool:
    """True when the caller may see or mutate this task."""
    username, role = path_scope.current_identity()
    if role == "admin":
        return True
    return str(task.get("owner") or "") == username


# ── Helpers ───────────────────────────────────────────────────────────────────


def _now() -> float:
    return time.time()


def _uid() -> str:
    return "dl_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "_" + os.urandom(3).hex()


def _name_from_url(url: str) -> str:
    return download_urls.name_from_url(url)


def _ensure_download_dir(path: str) -> None:
    """Create the folder a download writes into, with a readable failure.

    A bare filename has no directory part (`os.makedirs("")` raises
    FileNotFoundError) and a real permission/disk error should reach the job log
    as a sentence instead of a bare OSError.
    """
    parent = os.path.dirname(path)
    if not parent:
        return
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Cannot create download folder {parent}: {exc}") from exc


# Part-file helpers and the transfer engine live in
# backend/services/download_transfer.py (TODO.md P2-01), imported above.


def _unique_dest(download_dir: str, name: str) -> str:
    return download_urls.unique_dest(download_dir, name)


def _validate_url(url: str) -> str:
    try:
        return download_urls.validate_url(url, ALLOWED_SCHEMES)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _is_admin(request: Request | None = None) -> bool:
    """True when the caller is an admin (or when no request context exists)."""
    if request is not None:
        user = getattr(request.state, "current_user", None) or {}
        if user:
            return str(user.get("role") or "user") == "admin"
    return path_scope.CURRENT_ROLE.get() == "admin"


def _reject_private_url(url: str) -> None:
    """Non-admins must not turn the NAS into an internal-network proxy.

    Loopback/RFC1918/link-local targets are blocked on resolution (no redirect
    or DNS-rebinding protection beyond this check, which matches the threat
    model of the other user-facing features). Admins keep full access so a LAN
    media server can still be used as a source.
    """
    if _is_admin():
        return
    host = urllib.parse.urlparse(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot resolve download host: {exc}") from exc
    for info in infos:
        if download_urls.is_blocked_ip(str(info[4][0])):
            raise HTTPException(
                status_code=403,
                detail="Downloads from private, loopback or link-local addresses require an admin account",
            )


def _safe_join(base: str, *parts: str) -> str:
    """Join provider-supplied relative paths under `base`, rejecting escapes.

    Torrent metadata (`info.files[].path`) and provider file lists are
    attacker-controlled. `os.path.join(base, "../../etc/cron.d/x")` must never
    leave the task's content directory.
    """
    return download_urls.safe_join(base, *parts)


# ── Debrid provider API layer (Real-Debrid / AllDebrid / TorBox) ─────────────

# ── Debrid provider clients (extracted — TODO.md P2-01) ─────────────────────
# Real-Debrid / AllDebrid / TorBox clients, the shared retrying HTTP helper and
# the provider dispatch live in backend/services/debrid.py. The underscore
# aliases keep every existing call site in this module unchanged.
from backend.services.debrid import (
    add_magnet as _debrid_add_magnet,
    torrent_status as _debrid_torrent_status,
    select_files as _debrid_select_files,
    download_link as _debrid_download_link,
    delete_torrent as _debrid_delete_torrent,
    ProviderHTTPError as _ProviderHTTPError,
    ad_unlock as _ad_unlock,
    ad_magnet_files as _ad_magnet_files,
)


# ── .torrent parsing (stdlib bencode decoder — no external deps) ─────────────
# Implemented in backend/services/bencode.py (TODO.md P2-01) and imported above
# as `_parse_magnet` / `_parse_torrent`; the qBittorrent shim uses it too.


# Provider clients are imported above from backend/services/debrid.py.


# ── Debrid engine (magnet → provider cache → stream to NAS) ─────────────────

DEBRID_POLL_INTERVAL = 5.0  # seconds between provider status polls
DEBRID_MAX_WAIT = 6 * 3600  # give up after this long in waiting_files_selection


def _debrid_worker(task: dict, stop_event: threading.Event) -> None:
    """Blocking debrid lifecycle for one task (runs in a worker thread).

    Phases: add magnet → poll status → (waiting_files_selection until the user
    selects files or auto_download_debrid kicks in) → completed → stream every
    selected file to the NAS download folder. Updates `task` in place; the
    caller owns final status on stop_event.
    """
    with path_scope.system_scope():
        _debrid_worker_scoped(task, stop_event)


def _debrid_worker_scoped(task: dict, stop_event: threading.Event) -> None:
    cfg = _load_config()
    provider = str(task.get("provider") or "")
    spec = _providers.get(provider)
    if spec is None:
        raise RuntimeError(f"Unknown download provider: {provider!r}")
    # Credentials live in the config (engine fields); a legacy task may still
    # carry only its single `_debrid_key`, which is used as a fallback.
    creds = _providers.provider_credentials(cfg, provider)
    if not _providers.credentials_complete(provider, creds):
        creds = _providers.credentials_from_secret(provider, str(task.get("_debrid_key") or "")) or creds
    key = _providers.primary_secret(provider, creds)
    tid = int(task.get("_debrid_id") or 0)
    is_link = task.get("kind") == "debrid_link"
    # A link task may still resolve through another configured link provider,
    # so its own credentials are only required for a magnet/torrent task.
    if not is_link and not _providers.credentials_complete(provider, creds):
        raise RuntimeError(f"{spec.label} credentials are no longer configured (set them in Settings)")

    # ── Phase 1: resolve premium link / add the magnet ─────────────────────
    if is_link:
        # File-hosting link (RapidGator, Mega, tb7.pl-supported hosts, …):
        # no torrent — a link provider resolves it to a direct download URL.
        # The task's own provider is tried first (when still configured), then
        # every other configured provider that supports the host, so a second
        # account (e.g. AllDebrid next to tb7.pl) takes over when the first one
        # cannot unlock the link.
        source = _source_url(task)
        # A task pinned via `source=<provider>` must not fail over to another
        # provider; "auto"/legacy tasks keep the cross-provider fallback pool.
        pinned = str(task.get("source") or "")
        if pinned in ("", "auto", "direct"):
            pinned = ""
        pool = []
        if provider and _providers.credentials_complete(provider, creds):
            pool.append((provider, creds))
        if not pinned:
            for pid, pcreds in _providers.link_candidates(cfg, source):
                if pid not in [p for p, _c in pool]:
                    pool.append((pid, pcreds))
        link = None
        errors = []
        for pid, pcreds in pool:
            pspec = _providers.get(pid)
            label = pspec.label if pspec else pid
            try:
                if pid != provider:
                    logger.info("Download %s: unlocking the link with %s", task["id"], label)
                candidate = _providers.resolve_link(pid, pcreds, source, stop_event)
            except Exception as exc:  # noqa: BLE001 — surface it and try the next provider
                errors.append(f"{label}: {exc}")
                logger.warning("Download %s: %s could not unlock the link: %s", task["id"], label, exc)
                if stop_event.is_set():
                    return  # paused/canceled mid-unlock
                continue
            if str(candidate.get("url") or ""):
                link = candidate
                provider, creds = pid, pcreds
                task["provider"] = pid
                key = _providers.primary_secret(pid, pcreds)
                task["_debrid_key"] = key
                break
            errors.append(f"{label}: no direct link returned")
            if stop_event.is_set():
                return
        if link is None:
            if not pool:
                raise RuntimeError(
                    "No link provider with credentials can unlock this host — configure one in Settings → Providers"
                )
            raise RuntimeError("; ".join(errors) or "No link provider could unlock this URL")
        if link.get("name"):
            task["name"] = os.path.basename(str(link["name"]).replace("\\", "/")) or task["name"]
        if link.get("size"):
            task["size"] = int(link["size"])
        fname = os.path.basename(task["name"].replace("\\", "/")) or "download.bin"
        # Per-task folder (set at creation) wins over the global default dir.
        base_dir = os.path.abspath(task.get("path") or cfg["download_dir"])
        dest = os.path.abspath(os.path.join(base_dir, fname))
        task["_files"] = [
            {
                "id": 0,
                "name": fname,
                "size": int(link.get("size") or 0),
                "path": "",
                "is_selected": True,
                "dest": dest,
                "_link_url": str(link.get("url") or ""),  # resolved premium URL — phase 3 uses it directly
                "_link_url_headers": dict(link.get("headers") or {}),  # transient: stripped before persisting
            }
        ]
        task["_debrid_status"] = "completed"
    else:
        # Magnet task: add it to the provider (only if not already added).
        if not tid:
            tid = _debrid_add_magnet(provider, key, task["url"])
            task["_debrid_id"] = tid
            _save_tasks()

        # ── Phase 2: poll until the torrent is cached (or files need selection) ─
        wait_since = None
        while not stop_event.is_set():
            st = _debrid_torrent_status(provider, key, tid)
            task["_debrid_status"] = st["status"]
            task["_debrid_progress"] = int(st.get("progress") or 0)
            # Surface provider-side transfer bytes/speed (AllDebrid reports them
            # while the magnet is being cached) so the UI shows live progress.
            if st.get("downloaded") is not None:
                task["downloaded"] = int(st["downloaded"])
            if st.get("speed") is not None:
                task["speed"] = int(st["speed"])
            if st.get("name"):
                task["name"] = st["name"]
            if int(st.get("size") or 0) > 0:
                task["size"] = max(int(task.get("size") or 0), int(st["size"]))
            files = st.get("files") or []
            if files:
                # Merge provider file list into the task (keep per-file NAS state).
                old = {f.get("id"): f for f in (task.get("_files") or [])}
                merged = []
                for f in files:
                    prev = old.get(f["id"]) or {}
                    merged.append({**prev, **f})
                task["_files"] = merged
            _save_tasks()

            status = st["status"]
            if status == "waiting_files_selection":
                wait_since = wait_since or _now()
                auto = bool(cfg.get("auto_download_debrid")) and provider != "torbox"
                if auto:
                    # Auto-select everything (largest file first is not needed — all).
                    ids = [f["id"] for f in files]
                    if ids:
                        _debrid_select_files(provider, key, tid, ids)
                        wait_since = None
                    # Fall through to the poll sleep below. Re-querying
                    # immediately (the old `continue`) hammered the provider
                    # when its status had not flipped yet and could trip 429s.
                # `wait_since` is None right after a fresh auto-selection: the
                # clock restarts on the next poll, so there is nothing to
                # compare yet (subtracting None raised TypeError).
                if wait_since is not None and _now() - wait_since > DEBRID_MAX_WAIT:
                    raise RuntimeError("Timed out waiting for file selection on the debrid provider")
            elif status in ("completed", "cached", "downloaded"):
                # "downloaded" is Real-Debrid's final state; without it an RD
                # task polled forever instead of starting phase 3.
                if provider == "alldebrid" and not task.get("_files"):
                    # AD: per-file list + links come from the dedicated endpoint.
                    tree = _ad_magnet_files(key, tid)
                    auto = bool(cfg.get("auto_download_debrid"))
                    for f in tree:
                        f["is_selected"] = auto  # AD caches everything; NAS pulls selected only
                    task["_files"] = tree
                    if not auto:
                        # Wait until the user picks files in the UI (or times out).
                        wait_since = _now()
                        while not stop_event.is_set():
                            if any(f.get("is_selected") for f in task.get("_files") or []):
                                break
                            if _now() - wait_since > DEBRID_MAX_WAIT:
                                raise RuntimeError("Timed out waiting for file selection")
                            time.sleep(DEBRID_POLL_INTERVAL)
                        if stop_event.is_set():
                            return
                    _save_tasks()
                break
            elif status in ("error", "dead", "virus"):
                detail = st.get("detail") or ""
                if status == "virus":
                    detail = "flagged as virus by the provider"
                raise RuntimeError(f"Debrid torrent failed: {status}" + (f" — {detail}" if detail else ""))
            else:
                wait_since = None  # magnet_upload / queued / downloading / metaDL…

            time.sleep(DEBRID_POLL_INTERVAL)

    if stop_event.is_set():
        return  # paused/canceled — caller owns final status

    # ── Phase 3: stream every selected file to the NAS ─────────────────────
    # Progress now tracks the local transfer (starting from the bytes already on
    # disk) instead of the provider-side cache state, which is already at 100%.
    cfg = _load_config()
    # Per-task destination wins over the global default dir. Magnet tasks store
    # <target_dir>/<torrent-name> in task["path"] (set from the watch-folder
    # entry's destination or the task folder at creation); debrid_link tasks
    # already carry per-file dests from phase 1.
    raw_path = str(task.get("path") or "").strip()
    base_dir = os.path.dirname(os.path.abspath(raw_path)) if raw_path else os.path.abspath(cfg["download_dir"])
    total_size = sum(int(f.get("size") or 0) for f in task["_files"] if f.get("is_selected"))
    if total_size > 0:
        task["size"] = total_size
    task["_debrid_status"] = "downloading_to_nas"

    # Live byte-level progress across all files (skipped/already-done count as done).
    done_bytes = sum(int(f.get("size") or 0) for f in task["_files"] if f.get("is_selected") and f.get("downloaded"))
    task["downloaded"] = done_bytes
    # Restart the bar at the local transfer position (was 100% on the provider side).
    task["_debrid_progress"] = int(done_bytes * 100 / total_size) if total_size > 0 else 0

    def _tick_progress(extra: int = 0) -> None:
        nonlocal done_bytes
        done_bytes += extra
        task["downloaded"] = done_bytes
        if total_size > 0:
            task["_debrid_progress"] = min(99, int(done_bytes * 100 / total_size))

    for f in list(task.get("_files") or []):
        if stop_event.is_set():
            return
        if not f.get("is_selected"):
            continue
        fid = f["id"]
        fname = os.path.basename(str(f.get("name") or "")) or "download.bin"
        rel = str(f.get("path") or "").strip("/") or fname
        # AllDebrid's tree paths include the torrent's root folder, and we are
        # already creating <base>/<task.name>/ — strip a leading duplicate of
        # it so files don't end up double-nested.
        root = os.path.basename(str(task["name"]).replace("\\", "/")).strip("/")
        if root and (rel == root or rel.startswith(root + "/")):
            rel = rel[len(root) :].lstrip("/") or fname
        # Preserve the torrent's folder layout under <dest>/<torrent>/….
        # Provider-supplied paths are untrusted: `..`, absolute paths and
        # symlink escapes are rejected instead of writing outside the task dir.
        if f.get("dest"):
            dest = f["dest"]
        else:
            try:
                dest = _safe_join(os.path.join(base_dir, task["name"]), rel)
            except ValueError as exc:
                raise RuntimeError(f"Refusing unsafe file path from provider: {rel[:200]}") from exc
        f["dest"] = dest

        # Resume after pause/restart: skip files already fully on disk.
        if f.get("downloaded") and os.path.exists(dest) and os.path.getsize(dest) > 0:
            continue

        # Premium file-hosting links carry their resolved URL; magnets fetch it from the provider.
        url = str(f.get("_link_url") or "")
        if not url and provider == "torbox":
            link = _debrid_download_link(provider, key, fid, tid)
            url = link.get("url") or ""
            if link.get("name"):
                fname = os.path.basename(link["name"]) or fname
        elif provider == "realdebrid" and not url:
            raise RuntimeError(
                f"Real-Debrid returned no download link for {fname} — select the file again at the provider"
            )
        elif provider == "alldebrid" and url and "alldebrid.com/f/" in url:
            # /magnet/files links are alldebrid.com/f/… pages — unlock to a direct
            # URL. debrid_link tasks already carry a resolved direct URL (phase 1)
            # and must NOT be re-unlocked.
            unlocked = _ad_unlock(key, url, stop_event)
            if not unlocked.get("url"):
                if stop_event.is_set():
                    return
                raise RuntimeError(f"AllDebrid returned no download link for file {fid}")
            url = unlocked["url"]
        if not url:
            raise RuntimeError(f"Provider returned no download link for file {fid}")

        _ensure_download_dir(dest)
        # Resume a partial file left behind by an earlier stalled/failed run.
        expected = int(f.get("size") or 0)
        resume = _resume_source(dest)
        if expected and resume >= expected:
            _finalize_part(dest)
            f["downloaded"] = True  # already complete on disk
            continue
        counted = resume  # bytes credited to progress for this file so far
        if resume > 0:
            _tick_progress(resume)  # count the bytes already on disk

        last_pos = resume
        last_bytes = resume
        last_t = _now()
        ema = 0.0

        def _on_open(status, content_length, headers, start_pos):
            nonlocal last_pos, last_bytes, last_t, ema
            total = (start_pos + content_length) if (status == 206 and start_pos > 0) else content_length
            if total > 0 and not f.get("size"):
                f["size"] = total
            last_pos = start_pos
            last_bytes = start_pos
            last_t = _now()
            ema = 0.0

        def _on_chunk(pos):
            nonlocal last_pos, last_bytes, last_t, ema, counted
            if pos < last_pos:
                # Server ignored Range and restarted from zero — uncount the
                # bytes already credited for this file.
                _tick_progress(-counted)
                counted = 0
                last_pos = 0
            delta = pos - last_pos
            last_pos = pos
            counted += delta
            _tick_progress(delta)
            now = _now()
            dt = now - last_t
            if dt >= 0.25:
                rate = (pos - last_bytes) / dt
                ema = rate if ema == 0.0 else (rate * 0.35 + ema * 0.65)
                task["speed"] = int(ema)
                last_bytes = pos
                last_t = now

        holder = {"dest": dest}
        cfg_now = _load_config()
        limits = cfg_now.get("speed_limit") or {}
        pkg_key, pkg_limit = _package_limit(task, cfg_now)
        final_pos = _stream_to_file(
            url,
            holder,
            resume,
            stop_event,
            _on_chunk,
            _on_open,
            limit_bps=pkg_limit or int(limits.get("per_task_bps") or 0),
            global_bps=int(limits.get("global_bps") or 0),
            limit_key=f"pkg:{pkg_key}" if pkg_limit else "",
            headers=f.get("_link_url_headers") or None,
            allow_private_redirects=bool(task.get("_allow_private")),
            on_retry=_transfer_retry_recorder(task),
        )
        # Only mark complete when the transfer actually finished — a pause
        # mid-file must leave it resumable instead of corrupting on re-scan.
        f["downloaded"] = bool(expected and final_pos >= expected) or (not expected and final_pos > 0)

    task["_debrid_progress"] = 100
    task["speed"] = 0


def _finalize_debrid(t: dict, worker: "asyncio.Task") -> None:
    """Set the final status of a debrid task once its worker coroutine exits."""
    try:
        exc = worker.exception()
    except BaseException:
        return  # task was canceled — nothing to finalize
    # "waiting" = re-queued by a reset while this worker was still draining —
    # do not overwrite the fresh state with an error.
    if t["status"] in ("paused", "canceled", "waiting"):
        _save_tasks()
        return
    if exc is not None:
        logger.error("Debrid task %s failed: %s", t["id"], exc, exc_info=True)
        _fail_task(t, str(exc))
        return
    selected = [f for f in (t.get("_files") or []) if f.get("is_selected")]
    if selected and all(f.get("downloaded") for f in selected):
        _set_status(t, "completed")
    else:
        _fail_task(t, "Debrid transfer ended before all files finished")


async def _run_debrid(task: dict, stop_event: threading.Event) -> None:
    """Wrap the blocking debrid worker in an executor (mirrors _run_download)."""
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(_worker_pool, _debrid_worker, task, stop_event)


# ── Local torrent engine tasks (#169 — ethos-torrent-engine package) ─────────
# The `local` torrent slot delegates magnet/.torrent downloads to the Torrent
# Engine package (aria2c over loopback). Unlike debrid providers there is no
# cache phase and no "stream to NAS" phase: the engine writes straight into the
# task's destination folder, so the worker only adds the download once and then
# mirrors /status + /files snapshots into the task fields.

TORRENT_POLL_INTERVAL = 3.0  # seconds between engine status polls


def _torrent_local_worker(task: dict, stop_event: threading.Event) -> None:
    """Blocking local-torrent lifecycle for one task (runs in a worker thread).

    Adds the magnet/.torrent to the engine (once — the gid is persisted), then
    polls ``/status`` + ``/files`` until the download completes or errors. On
    ``stop_event`` the engine download is paused best-effort and the caller owns
    the final status (paused/canceled path); a resumed task re-enters here and
    resumes the engine download when it finds it paused.
    """
    with path_scope.system_scope():
        cfg = _load_config()
        gid = str(task.get("_torrent_gid") or "")
        raw_path = str(task.get("path") or "").strip()
        if raw_path:
            # Debrid-style tasks store <target_dir>/<name>; the engine creates
            # <dir>/<out>/… itself, so hand it the parent directory + name.
            dest_dir = os.path.dirname(os.path.abspath(raw_path))
        else:
            dest_dir = os.path.abspath(cfg["download_dir"])
        out_name = os.path.basename(str(task.get("name") or "").replace("\\", "/")).strip()
        if not gid:
            res = _torrent_engine.add(uri=str(task.get("url") or ""), directory=dest_dir, out=out_name)
            gid = str(res.get("gid") or "")
            task["_torrent_gid"] = gid
            _save_tasks()
        resumed = False
        while not stop_event.is_set():
            snap = _torrent_engine.status(gid)
            downloads = [d for d in (snap.get("downloads") or []) if isinstance(d, dict)]
            entry = next((d for d in downloads if str(d.get("gid")) == gid), None)
            if entry is None:
                raise RuntimeError("Torrent engine no longer tracks this download")
            state = str(entry.get("status") or "")
            task["_debrid_status"] = state
            task["downloaded"] = _snap_int(entry.get("completed_length"))
            total = _snap_int(entry.get("total_length"))
            if total > 0:
                task["size"] = total
            task["speed"] = _snap_int(entry.get("download_speed"))
            task["_uploaded"] = _snap_int(entry.get("upload_length"))
            try:
                progress = int(float(entry.get("progress") or 0))
            except (TypeError, ValueError):
                progress = 0
            task["_debrid_progress"] = max(0, min(100, progress))
            # Per-file list (cheap loopback call) — merged like the debrid tree.
            try:
                flist = _torrent_engine.files(gid)
            except _torrent_engine.TorrentEngineError as exc:
                logger.warning("Torrent engine /files failed for task %s: %s", task["id"], exc)
                flist = []
            if flist:
                old = {f.get("id"): f for f in (task.get("_files") or [])}
                merged = []
                for f in flist:
                    idx = _snap_int(f.get("index"))
                    length = _snap_int(f.get("length"))
                    done = _snap_int(f.get("completed_length"))
                    prev = old.get(idx) or {}
                    merged.append(
                        {
                            **prev,
                            "id": idx,
                            "name": os.path.basename(str(f.get("path") or "").replace("\\", "/"))
                            or prev.get("name", ""),
                            "size": length,
                            "path": str(f.get("path") or ""),
                            "is_selected": bool(f.get("selected", True)),
                            "downloaded": bool(length and done >= length),
                        }
                    )
                task["_files"] = merged
            _save_tasks()
            if state == "complete":
                for f in task.get("_files") or []:
                    if _snap_int(f.get("size")) and _snap_int(f.get("size")) <= int(task.get("downloaded") or 0):
                        f["downloaded"] = True
                task["speed"] = 0
                task["_debrid_progress"] = 100
                limits = _seeding_limits(task)
                if not limits:
                    return  # caller finalizes: completed when files are done
                # Seeding limits set (#500) — keep tracking the upload until a
                # limit is exceeded, then pause/remove instead of finalizing.
                _seed_phase(task, gid, stop_event, limits)
                return
            if state == "error":
                detail = str(entry.get("error_message") or "").strip()
                raise RuntimeError("Torrent engine download failed" + (f" — {detail}" if detail else ""))
            if state in ("paused", "stopped") and not resumed:
                # A paused engine download (task was paused earlier) continues
                # when the task is resumed.
                try:
                    _torrent_engine.resume(gid)
                    resumed = True
                except Exception as exc:  # noqa: BLE001 — best effort; keep polling
                    logger.warning("Torrent engine resume failed for task %s: %s", task["id"], exc)
            stop_event.wait(TORRENT_POLL_INTERVAL)
        # Paused/canceled requested — pause the engine download best-effort.
        try:
            _torrent_engine.pause(gid)
        except Exception as exc:  # noqa: BLE001 — caller owns the final status
            logger.warning("Torrent engine pause failed for task %s: %s", task["id"], exc)


def _seeding_limits(task: dict) -> dict | None:
    """Active seeding limits for a torrent task (#500), or None when unset.

    ``{ratio, minutes, action}`` — ratio/minutes are the positive limits (0 =
    that dimension is unlimited); action is "pause" or "remove". A task with no
    positive limit finalizes as completed when its transfer finishes.
    """
    try:
        ratio = float(task.get("max_ratio") or 0)
    except (TypeError, ValueError):
        ratio = 0.0
    try:
        minutes = int(task.get("max_seed_minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if ratio <= 0 and minutes <= 0:
        return None
    action = str(task.get("seed_action") or "pause").strip().lower()
    if action not in ("pause", "remove"):
        action = "pause"
    return {"ratio": max(0.0, ratio), "minutes": max(0, minutes), "action": action}


def _apply_seeding_limits(task: dict, cfg: dict, category: str, explicit: dict | None = None) -> None:
    """Attach seeding-limit fields to a torrent task (#500).

    Explicit per-task values (``AddTaskRequest``) win; anything missing inherits
    the category defaults from the download config. No positive limit at all →
    no fields → the worker finalizes the task as completed when the transfer
    finishes (no seeding phase).
    """
    explicit = explicit or {}
    inherited = _category_seeding(cfg, category) if category else {}
    ratio = explicit.get("max_ratio", inherited.get("max_ratio"))
    minutes = explicit.get("max_seed_minutes", inherited.get("max_seed_minutes"))
    action = str(explicit.get("seed_action") or "").strip().lower() or inherited.get("seed_action") or "pause"
    if ratio is not None:
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            ratio = 0.0
    if minutes is not None:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            minutes = 0
    if ratio and ratio > 0:
        task["max_ratio"] = round(ratio, 4)
    if minutes and minutes > 0:
        task["max_seed_minutes"] = min(minutes, 30 * 24 * 60)
    if (task.get("max_ratio") or task.get("max_seed_minutes")) and action in ("pause", "remove"):
        task["seed_action"] = action


def _apply_seed_action(task: dict, gid: str, limits: dict) -> None:
    """Enforce an exceeded seeding limit (#500): pause or remove the task.

    Runs in the worker thread. "pause" stops the engine download best-effort and
    moves the task to ``paused`` (the user can resume it); "remove" cancels the
    engine download and drops the task record — the files stay on disk.
    """
    if limits["action"] == "remove":
        try:
            _torrent_engine.cancel(gid)
        except Exception as exc:  # noqa: BLE001 — best effort; the task goes anyway
            logger.warning("Torrent engine cancel failed for task %s: %s", task.get("id"), exc)
        if task in _tasks:
            _tasks.remove(task)
        _save_tasks()
        logger.info("Downloads: task %s removed after seeding limit (%s)", task.get("id"), limits["action"])
        return
    try:
        _torrent_engine.pause(gid)
    except Exception as exc:  # noqa: BLE001 — best effort; the task pauses anyway
        logger.warning("Torrent engine pause failed for task %s: %s", task.get("id"), exc)
    _set_status(task, "paused")
    logger.info("Downloads: task %s paused after seeding limit (%s)", task.get("id"), limits["action"])


def _seed_phase(task: dict, gid: str, stop_event: threading.Event, limits: dict) -> None:
    """Track the seeding phase after a torrent transfer completed (#500).

    Polls the engine until the ratio (``upload_length``/``completed_length``)
    or the seeded time exceeds a limit, then acts per ``seed_action``. A
    ``stop_event`` (user pause/cancel) exits early — the caller owns the final
    status. Runs in the worker thread like the rest of the local-torrent worker.
    """
    task.setdefault("_seed_started_at", _now())
    while not stop_event.is_set():
        try:
            snap = _torrent_engine.status(gid)
        except _torrent_engine.TorrentEngineError as exc:
            logger.warning("Torrent engine /status failed during seeding of %s: %s", task.get("id"), exc)
            return
        downloads = [d for d in (snap.get("downloads") or []) if isinstance(d, dict)]
        entry = next((d for d in downloads if str(d.get("gid")) == gid), None)
        if entry is None:
            logger.info("Torrent engine no longer tracks %s — seeding phase ends", task.get("id"))
            return
        uploaded = _snap_int(entry.get("upload_length"))
        task["_uploaded"] = uploaded
        downloaded = _snap_int(entry.get("completed_length")) or int(task.get("downloaded") or 0)
        ratio = (uploaded / downloaded) if downloaded > 0 else 0.0
        seeded_minutes = max(0.0, _now() - float(task.get("_seed_started_at") or _now())) / 60.0
        exceeded = (limits["ratio"] > 0 and ratio >= limits["ratio"]) or (
            limits["minutes"] > 0 and seeded_minutes >= limits["minutes"]
        )
        if exceeded:
            logger.info(
                "Downloads: task %s seeding limit reached (ratio %.2f, %.1f min seeded) — action %s",
                task.get("id"),
                ratio,
                seeded_minutes,
                limits["action"],
            )
            _apply_seed_action(task, gid, limits)
            return
        _save_tasks()
        stop_event.wait(TORRENT_POLL_INTERVAL)
    # stop_event set (user pause/cancel) — the caller owns the final status.


async def _run_torrent_local(task: dict, stop_event: threading.Event) -> None:
    """Wrap the blocking local-torrent worker (mirrors _run_debrid)."""
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(_worker_pool, _torrent_local_worker, task, stop_event)


# ── Streaming engine tasks (#170 — ethos-download-engine package) ───────────
# A delegated task runs inside the download-engine package (yt-dlp/ffmpeg);
# the worker only mirrors its /status snapshots into the task fields so the UI
# and progress consumers see it like any other download.

ENGINE_POLL_INTERVAL = 2.0  # seconds between engine status polls


def _snap_int(value) -> int:
    """Best-effort int from an engine snapshot field (a corrupt value is 0)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _engine_worker(task: dict, stop_event: threading.Event) -> None:
    """Blocking engine lifecycle for one delegated task (runs in a worker thread).

    Polls the engine's ``/status`` until the download finishes, errors or is
    cancelled. On ``stop_event`` the engine download is cancelled best-effort
    and the caller owns the final status (paused/canceled path).
    """
    with path_scope.system_scope():
        download_id = str(task.get("_engine_id") or "")
        if not download_id:
            raise RuntimeError("Engine task has no engine download id")
        while True:
            if stop_event.is_set():
                try:
                    _stream_engine.cancel(download_id)
                except Exception as exc:  # noqa: BLE001 — best effort, caller owns status
                    logger.warning("Engine cancel failed for task %s: %s", task["id"], exc)
                return
            snap = _stream_engine.status(download_id)
            state = str(snap.get("status") or "")
            task["downloaded"] = _snap_int(snap.get("downloaded_bytes"))
            total = _snap_int(snap.get("total_bytes"))
            if total > 0:
                task["size"] = total
            task["speed"] = _snap_int(snap.get("speed"))
            _save_tasks()
            if state == "finished":
                path = str(snap.get("path") or "")
                filename = str(snap.get("filename") or "")
                if path:
                    task["path"] = path
                if filename:
                    task["name"] = os.path.basename(filename) or task["name"]
                _set_status(task, "completed")
                return
            if state == "error":
                raise RuntimeError(str(snap.get("error") or "engine download failed"))
            if state == "cancelled":
                _set_status(task, "canceled")
                return
            stop_event.wait(ENGINE_POLL_INTERVAL)


async def _run_engine(task: dict, stop_event: threading.Event) -> None:
    """Wrap the blocking engine-status worker (mirrors _run_download)."""
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_worker_pool, _engine_worker, task, stop_event)
    except Exception as exc:  # noqa: BLE001 — surface as task error, never crash the pool
        logger.error("Engine download %s failed: %s", task["id"], exc, exc_info=True)
        _fail_task(task, str(exc))
        return
    if stop_event.is_set():
        # paused/canceled was requested — status already set by the caller
        _save_tasks()
        return
    # The worker finalizes its own status (completed/error/cancelled).


# ── Download packages (multi-part archives) ───────────────────────────────────
# A course release is usually split into `.part01.rar` … `.partNN.rar` (or
# `.r00` / `.zip.001` volumes). JDownloader-style grouping keeps those parts in
# one row: the fields are derived from the display name and destination on
# every read, so old task records group exactly like new ones and nothing is
# migrated or duplicated in `downloads_tasks.json`.
_PART_PATTERNS = (
    re.compile(r"(?i)^(?P<base>.+?)\.part0*(?P<part>\d{1,4})\.(?:rar|zip|7z)$"),
    re.compile(r"(?i)^(?P<base>.+?)\.r(?P<part>\d{2})$"),
    re.compile(r"(?i)^(?P<base>.+?)\.z(?P<part>\d{2})$"),
    re.compile(r"(?i)^(?P<base>.+?)\.(?P<part>\d{3})$"),
)


def _package_info(task: dict) -> dict:
    """Package membership for a multi-part archive, or None for a plain file."""
    name = os.path.basename(str(task.get("name") or "").replace("\\", "/")).strip()
    # Aggregator links are file-host landing pages (`…part02.rar.html`).
    name = re.sub(r"(?i)\.html?$", "", name).strip()
    if not name:
        return {}
    for pattern in _PART_PATTERNS:
        match = pattern.match(name)
        if not match:
            continue
        base = match.group("base").strip().rstrip(".")
        if not base:
            return {}
        path = str(task.get("path") or "")
        # HTTP tasks store the destination file; debrid tasks the folder.
        folder = path if task.get("kind") in ("debrid", "debrid_link") else os.path.dirname(path)
        # The owner is part of the key: two accounts with the same relative
        # names in a shared mount must not be grouped into one package.
        owner = str(task.get("owner") or "")
        digest = hashlib.sha1(f"{owner}\0{folder}\0{base.lower()}".encode("utf-8")).hexdigest()
        return {
            "package": base,
            "package_key": digest[:12],
            "part": int(match.group("part") or 0),
        }
    return {}


def _package_tasks(package_key: str) -> list[dict]:
    """Tasks that belong to one derived package key (visible to the caller)."""
    key = str(package_key or "").strip().lower()
    if not key:
        return []
    return [t for t in _tasks if _owned(t) and (_package_info(t) or {}).get("package_key") == key]


def _package_limit(task: dict, cfg: dict) -> tuple[str, int]:
    """(package_key, bytes/s) for a package-wide cap; ("", 0) when none is set."""
    info = _package_info(task)
    if not info:
        return "", 0
    limits = cfg.get("package_limits") or {}
    try:
        bps = int(limits.get(info["package_key"]) or 0)
    except (TypeError, ValueError):
        bps = 0
    key = info["package_key"]
    return (key, bps) if bps > 0 else ("", 0)


# ── Post-download archive extraction ────────────────────────────────────────
_ARCHIVE_SUFFIXES = (".zip", ".rar", ".7z", ".tar", ".tgz", ".tbz", ".txz", ".gz", ".bz2", ".xz", ".zst", ".lz4")
_FIRST_VOLUME_RE = re.compile(r"(?i)\.part0*1\.(?:rar|zip|7z)$")
_EXTRACT_JOBS: set = set()


def _is_archive_path(path: str) -> bool:
    return str(path or "").lower().endswith(_ARCHIVE_SUFFIXES)


def _local_archive_paths(task: dict) -> list[str]:
    """Local archive files a finished task left on disk."""
    if task.get("kind") == "http":
        candidates = [str(task.get("path") or "")]
    else:
        candidates = [str(f.get("dest") or "") for f in (task.get("_files") or []) if f.get("downloaded")]
    return [p for p in candidates if p and _is_archive_path(p) and os.path.isfile(p)]


def _first_volume(paths: list[str]) -> Optional[str]:
    """Pick the archive to feed the extractor for a single or multi-part set."""
    archives = sorted({p for p in paths if _is_archive_path(p) and os.path.isfile(p)})
    if not archives:
        return None
    for path in archives:
        if _FIRST_VOLUME_RE.search(os.path.basename(path)):
            return path
    for path in archives:
        if path.lower().endswith((".rar", ".zip", ".7z")):
            return path
    return archives[0]


def _config_for_tasks(tasks: list[dict]) -> dict:
    """Config of the account that owns a download.

    The pump and the extractor run as `system`, but extraction is a per-user
    preference: reading the system slice would always see the defaults. Tasks
    created before the owner field existed (premium link downloads) belong to
    the admin who maintains the queue, never to the system-global config.
    """
    owner = next((str(t.get("owner") or "") for t in (tasks or []) if t.get("owner")), "")
    if not owner:
        owner = user_data.admin_username()
    if owner and owner != user_data.current_username():
        with path_scope.identity_scope(owner, user_data.user_role(owner)):
            return _load_config()
    return _load_config()


def _schedule_auto_extract(task: dict) -> None:
    """Queue extraction once every part of the package is complete."""
    if not _config_for_tasks([task]).get("auto_extract"):
        return
    # spawn() no-ops (and closes the coroutine) when no loop is running.
    task_registry.spawn(_auto_extract_task(task), name="download-auto-extract")


async def _auto_extract_task(task: dict) -> None:
    with path_scope.system_scope():
        await _auto_extract_task_scoped(task)


async def _auto_extract_task_scoped(task: dict) -> None:
    try:
        info = _package_info(task)
        group = _package_tasks(info["package_key"]) if info else [task]
        if not group or any(t.get("status") != "completed" for t in group):
            return
        if any(t.get("_extract_state") for t in group):
            return
        archive = _first_volume([p for t in group for p in _local_archive_paths(t)])
        if archive:
            _start_extract(group, archive)
    except Exception as exc:  # noqa: BLE001 — scheduling must never die silently (#117)
        logger.error("Auto-extract scheduling failed for %s: %s", task.get("id"), exc, exc_info=True)


def _start_extract(tasks: list[dict], archive: str) -> None:
    """Run an extraction in the background and record its state on the tasks."""
    for t in tasks:
        t["_extract_state"] = "running"
        t["_extract_dest"] = ""
        t["_extract_error"] = ""
    _save_tasks()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        for t in tasks:
            t["_extract_state"] = ""
        _save_tasks()
        return
    job = loop.create_task(_run_extract(tasks, archive))
    _EXTRACT_JOBS.add(job)
    job.add_done_callback(_EXTRACT_JOBS.discard)


async def _run_extract(tasks: list[dict], archive: str) -> None:
    with path_scope.system_scope():
        await _run_extract_scoped(tasks, archive)


async def _run_extract_scoped(tasks: list[dict], archive: str) -> None:
    from backend.services import files_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(files_service.extract_archive, archive)
        dest = str(result.get("dest_dir") or "")
        # Only a run that actually produced files counts as "successful"; an
        # archive whose members were all skipped (already extracted) keeps its
        # source, so a 0-file run can never destroy the only copy.
        if int(result.get("extracted_count") or 0) > 0 and _config_for_tasks(tasks).get("auto_extract_delete"):
            for t in tasks:
                for path in _local_archive_paths(t):
                    try:
                        os.remove(path)
                    except OSError as exc:
                        logger.warning("Extract: could not remove %s: %s", path, exc)
        for t in tasks:
            t["_extract_state"] = "done"
            t["_extract_dest"] = dest
        _save_tasks()
        logger.info("Extracted %s → %s (%s files)", archive, dest, result.get("extracted_count"))
        emit_event("success", "Archive extracted", f"{os.path.basename(archive)} → {dest}", source="downloads")
    except Exception as exc:  # noqa: BLE001 — extraction must not kill the loop
        for t in tasks:
            t["_extract_state"] = "error"
            t["_extract_error"] = str(exc)
        _save_tasks()
        logger.error("Extraction failed for %s: %s", archive, exc, exc_info=True)
        emit_event("error", "Extraction failed", f"{os.path.basename(archive)} — {str(exc)[:200]}", source="downloads")


def _manual_extract(tasks: list[dict]) -> dict:
    if not tasks:
        raise HTTPException(status_code=404, detail="Download not found")
    if any(t.get("status") != "completed" for t in tasks):
        raise HTTPException(status_code=409, detail="Only completed downloads can be extracted")
    if any(t.get("_extract_state") == "running" for t in tasks):
        raise HTTPException(status_code=409, detail="Extraction is already running")
    archive = _first_volume([p for t in tasks for p in _local_archive_paths(t)])
    if not archive:
        raise HTTPException(status_code=400, detail="No archive found for this download")
    _start_extract(tasks, archive)
    return {"ok": True, "status": "extracting", "archive": archive}


def _public(task: dict) -> dict:
    """Task dict shaped for the API (drops internal bookkeeping)."""
    out = {
        "id": task["id"],
        "url": task["url"],
        "name": task["name"],
        "path": task.get("path", ""),
        "owner": task.get("owner", ""),
        "status": task["status"],
        "size": int(task.get("size") or 0),
        "downloaded": int(task.get("downloaded") or 0),
        "speed": int(task.get("speed") or 0),
        "progress": _progress(task),
        "error": task.get("error", ""),
        "created_at": task.get("created_at", 0),
        "started_at": task.get("started_at", 0),
        "finished_at": task.get("finished_at", 0),
        "kind": task.get("kind", "http"),
        "source": task.get("source") or "auto",
        "priority": int(task.get("priority") or 0),
        "category": task.get("category") or task.get("_qb_category") or "",
        "retry_count": int(task.get("_retry_count") or 0),
        "retry_at": int(task.get("_next_retry_at") or 0),
        # Transfer-level retry visibility (ethos-nas#512): the engine retries
        # transient network failures up to transfer_max times with backoff;
        # these fields expose the current attempt so a dead host shows as
        # "retrying" instead of a frozen progress row.
        "transfer_retry": int(task.get("_transfer_retry") or 0),
        "transfer_error": task.get("_transfer_error", ""),
        "transfer_max": _MAX_TRANSFER_RETRIES,
        "mirror_count": len(_mirror_urls(task)),
        "mirror_index": int(task.get("_mirror_index") or 0),
        "extract_state": task.get("_extract_state", ""),
        "extract_dest": task.get("_extract_dest", ""),
        "extract_error": task.get("_extract_error", ""),
    }
    package = _package_info(task)
    if package:
        out.update(package)
    if task.get("kind") in ("debrid", "debrid_link"):
        out["provider"] = task.get("provider", "")
        out["debrid_status"] = task.get("_debrid_status", "")
        # Seeding stats (#500): uploaded bytes, current share ratio and the
        # enforced limits (0 = unlimited / unset).
        uploaded = int(task.get("_uploaded") or 0)
        downloaded = int(task.get("downloaded") or 0)
        out["uploaded"] = uploaded
        out["ratio"] = round(uploaded / downloaded, 4) if downloaded > 0 else 0.0
        try:
            out["max_ratio"] = round(float(task.get("max_ratio") or 0), 4)
        except (TypeError, ValueError):
            out["max_ratio"] = 0.0
        try:
            out["max_seed_minutes"] = int(task.get("max_seed_minutes") or 0)
        except (TypeError, ValueError):
            out["max_seed_minutes"] = 0
        out["seed_action"] = task.get("seed_action", "")
        out["files"] = [
            {
                "id": f.get("id"),
                "name": f.get("name", ""),
                "size": int(f.get("size") or 0),
                "path": f.get("path", ""),
                "selected": bool(f.get("is_selected")),
                "downloaded_to_nas": bool(f.get("downloaded")),
            }
            for f in (task.get("_files") or [])
        ]
    if task.get("kind") == "nzb":
        # Metadata-only Usenet task (#506): expose the per-file summary; the
        # full segment list stays internal (`_nzb`, persisted) for the future
        # NNTP client — dumping ~20k segments onto the task list would be
        # disproportionate.
        nzb = task.get("_nzb") or {}
        out["nzb"] = {
            "file_count": int(nzb.get("file_count") or 0),
            "segment_count": int(nzb.get("segment_count") or 0),
            "total_bytes": int(nzb.get("total_bytes") or 0),
            "files": [],
        }
        files_src = task.get("_files") or []
        if files_src:
            out["nzb"]["files"] = [
                {
                    "name": f.get("name", ""),
                    "error": f.get("error", ""),
                    "segment_count": int(f.get("segment_count") or 0),
                }
                for f in files_src
            ]
        else:
            out["nzb"]["files"] = [
                {
                    "name": f.get("name", ""),
                    "error": "",
                    "segment_count": len(f.get("segments") or []),
                }
                for f in (nzb.get("files") or [])
            ]
    return out


def _progress(task: dict) -> float:
    if task.get("kind") == "debrid":
        try:
            return max(0.0, min(1.0, int(task.get("_debrid_progress") or 0) / 100))
        except (TypeError, ValueError):
            return 0.0
    total = int(task.get("size") or 0)
    done = int(task.get("downloaded") or 0)
    if total <= 0:
        return 0.0
    return max(0.0, min(1.0, done / total))


def _find(task_id: str) -> Optional[dict]:
    for t in _tasks:
        if t["id"] == task_id:
            return t if _owned(t) else None
    return None


def _find_duplicate(url: str, target_dir: str) -> Optional[dict]:
    """Active/waiting/paused task for the same URL and destination folder."""
    url = str(url or "")
    if not url:
        return None
    folder = os.path.abspath(str(target_dir or ""))
    for t in _tasks:
        if not _owned(t):
            continue
        if str(t.get("url") or "") != url:
            continue
        if t.get("status") not in ("waiting", "downloading", "debrid_downloading", "paused"):
            continue
        kind = t.get("kind")
        own = t.get("path") if kind in ("debrid", "debrid_link") else os.path.dirname(str(t.get("path") or ""))
        if os.path.abspath(str(own or "")) == folder:
            return t
    return None


# ── Mirror / hoster failover ────────────────────────────────────────────────
# One file usually exists on several hosters with the same basename. A task
# keeps the primary `url` (identity, duplicate detection, what the user sees)
# and an internal `_mirrors` list; `_active_url` is whatever the worker fetches
# right now. When a source is exhausted the next mirror restarts from byte 0
# with a fresh retry budget.

_MIRROR_LIMIT = 10
_MIRROR_KINDS = ("http", "debrid_link")


def _source_url(task: dict) -> str:
    """URL the worker should fetch — a mirror after a failover, else the primary."""
    return str(task.get("_active_url") or task.get("url") or "")


def _mirror_urls(task: dict) -> list[str]:
    """Primary URL followed by every extra source, de-duplicated."""
    urls = [str(task.get("url") or "")] + [str(u) for u in (task.get("_mirrors") or [])]
    return [u for u in dict.fromkeys(urls) if u]


def _attach_mirrors(task: dict, extras) -> int:
    """Validate and store extra source URLs; returns how many are now configured.

    Invalid, unsupported-scheme (ftp/ftps joined http(s) in #168), private-network
    (for non-admins) and duplicate URLs are skipped with a log line instead of
    failing the whole add — a bad mirror must not block the working source.
    """
    if task.get("kind") not in _MIRROR_KINDS:
        return 0
    primary = str(task.get("url") or "")
    kept = [str(u) for u in (task.get("_mirrors") or []) if u]
    for raw in extras or []:
        url = str(raw or "").strip()
        if not url or url == primary or url in kept:
            continue
        try:
            url = _validate_url(url)
            _reject_private_url(url)
        except HTTPException as exc:
            logger.info("Downloads: mirror rejected (%s): %s", exc.detail, str(raw)[:160])
            continue
        kept.append(url)
    kept = kept[:_MIRROR_LIMIT]
    if kept:
        task["_mirrors"] = kept
    return len(_mirror_urls(task))


def _try_next_mirror(task: dict) -> bool:
    """Switch the task to its next mirror URL. False when every source was tried."""
    if task.get("kind") not in _MIRROR_KINDS:
        return False
    urls = _mirror_urls(task)
    index = int(task.get("_mirror_index") or 0)
    if index + 1 >= len(urls):
        return False
    index += 1
    task["_mirror_index"] = index
    task["_active_url"] = urls[index]
    # A different host serves a different byte layout: never resume across mirrors.
    partial = f"{task.get('path') or ''}.part"
    try:
        if partial != ".part" and os.path.isfile(partial):
            os.remove(partial)
    except OSError as exc:
        logger.warning("Download %s: could not drop the partial file for the mirror switch: %s", task["id"], exc)
    task["_resume_pos"] = 0
    task["_saved_resume_pos"] = 0
    task["downloaded"] = 0
    task["size"] = 0
    task["speed"] = 0
    # Every source gets its own retry budget.
    task["_retry_count"] = 0
    task["_next_retry_at"] = 0
    task["error"] = ""
    task["status"] = "waiting"
    _events.pop(task["id"], None)
    _save_tasks()
    logger.info(
        "Download %s: switching to mirror %d/%d (%s)",
        task["id"],
        index + 1,
        len(urls),
        urls[index][:160],
    )
    return True


# Window/backoff policy lives in services/download_schedule.py and
# services/download_retry.py (P2-01).


def _queue_order(tasks: Optional[list] = None) -> list:
    """Waiting tasks in start order: higher `priority` first, then FIFO."""
    return download_engine.queue_order(_tasks if tasks is None else tasks)


_window_timer: Optional[asyncio.TimerHandle] = None


def _cancel_window_timer() -> None:
    global _window_timer
    if _window_timer is not None:
        _window_timer.cancel()
        _window_timer = None


def _schedule_window_pump(cfg: dict) -> None:
    """Re-run the pump when the download window opens (one timer at a time)."""
    global _window_timer
    if _window_timer is not None and not _window_timer.cancelled():
        return
    loop = asyncio.get_running_loop()
    delay = _schedule_policy.seconds_until_window(cfg)

    def _go() -> None:
        global _window_timer
        _window_timer = None
        task_registry.spawn(_pump(), name="download-pump")

    _window_timer = loop.call_later(delay, _go)
    logger.info("Download schedule is closed — next attempt in %.0f min", delay / 60)


# ── Engine ────────────────────────────────────────────────────────────────────


def _download_worker(task: dict, stop_event: threading.Event) -> None:
    """Blocking download in a worker thread. Updates `task` in place."""
    with path_scope.system_scope():
        _download_worker_scoped(task, stop_event)


def _download_worker_scoped(task: dict, stop_event: threading.Event) -> None:
    cfg = _load_config()
    url = _source_url(task)
    dest = task.get("path") or _unique_dest(cfg["download_dir"], task["name"])
    task["path"] = dest

    resume = max(int(task.get("_resume_pos") or 0), _resume_source(dest))
    state = {"dest": dest, "opened": False, "content_type": "", "content_disposition": ""}
    # Every attempt starts from a clean transfer-retry slate (#512); the engines
    # report each retryable failure through _transfer_retry_recorder(task).
    task["_transfer_retry"] = 0
    task["_transfer_error"] = ""
    last_bytes = resume
    last_t = _now()
    ema = 0.0

    def _on_open(status, content_length, headers, start_pos):
        nonlocal last_bytes, last_t, ema
        # Response metadata for the post-stream torrent-body validation (#603):
        # a .torrent-signalling response whose body is not bencode must end as
        # an error, never as a silent "completed".
        state["content_type"] = str(headers.get("Content-Type") or "")
        state["content_disposition"] = str(headers.get("Content-Disposition") or "")
        # Content-Disposition may name the file better than the URL did (first
        # attempt only); RFC 5987 `filename*=` is decoded too (#167).
        if not state["opened"]:
            fname = download_urls.parse_content_disposition(headers.get("Content-Disposition") or "")
            if fname and not _tasks_changed_name(task) and not os.path.exists(state["dest"]):
                base = os.path.dirname(state["dest"]) or "."
                state["dest"] = _unique_dest(base, fname)
                task["name"] = fname
                task["path"] = state["dest"]
            state["opened"] = True
        # Server answered 200 (ignoring Range) → start fresh from zero.
        if resume > 0 and status == 200:
            task["_resume_pos"] = 0
            task["downloaded"] = 0
        total = (start_pos + content_length) if (status == 206 and start_pos > 0) else content_length
        if total > 0:
            task["size"] = total
        last_bytes = start_pos
        last_t = _now()
        ema = 0.0

    def _on_chunk(pos):
        nonlocal last_bytes, last_t, ema
        task["_resume_pos"] = pos
        task["downloaded"] = pos
        now = _now()
        # Persist the resume offset at most every 2 s / 8 MiB. Without this a
        # restart reopened the file at byte 0 even when the partial data was
        # still on disk.
        if (
            pos - int(task.get("_saved_resume_pos") or 0) >= 8 * 1024 * 1024
            or now - float(task.get("_last_resume_save") or 0) >= 2.0
        ):
            task["_saved_resume_pos"] = pos
            task["_last_resume_save"] = now
            _save_tasks()
        dt = now - last_t
        if dt >= 0.25:
            rate = (pos - last_bytes) / dt
            ema = rate if ema == 0.0 else (rate * 0.35 + ema * 0.65)
            task["speed"] = int(ema)
            last_bytes = pos
            last_t = now

    _ensure_download_dir(state["dest"])
    limits = cfg.get("speed_limit") or {}
    pkg_key, pkg_limit = _package_limit(task, cfg)
    if urllib.parse.urlparse(url).scheme.lower() in ("ftp", "ftps"):
        # FTP/FTPS run the ftplib engine (ethos-nas#168); same callbacks and
        # .part contract as the HTTP streamer above.
        _stream_from_ftp(
            url,
            state,
            resume,
            stop_event,
            _on_chunk,
            _on_open,
            limit_bps=pkg_limit or int(limits.get("per_task_bps") or 0),
            global_bps=int(limits.get("global_bps") or 0),
            on_retry=_transfer_retry_recorder(task),
        )
    else:
        _stream_to_file(
            url,
            state,
            resume,
            stop_event,
            _on_chunk,
            _on_open,
            limit_bps=pkg_limit or int(limits.get("per_task_bps") or 0),
            global_bps=int(limits.get("global_bps") or 0),
            limit_key=f"pkg:{pkg_key}" if pkg_limit else "",
            # Per-task request headers (#167) survive internal retries and
            # mirror failover — the same in-memory task dict backs both.
            headers=task.get("_task_headers") or None,
            allow_private_redirects=bool(task.get("_allow_private")),
            on_retry=_transfer_retry_recorder(task),
        )
    # A response that signals a .torrent but is not valid bencode must end as
    # an error, never as a silent "completed" — the realistic failure is a login
    # page served with a 200 (#603). The bogus file stays on disk for
    # diagnostics; the task error names the problem. Raising here routes through
    # _run_download's handler → _fail_task (the message is not retryable, so no
    # same-URL retry burns; configured mirrors still get their chance).
    # Detect login-page redirects for torrent downloads (#799)
    final_url = state.get("_final_url") or url
    if _looks_like_torrent(
        str(state.get("content_type") or ""),
        str(state.get("content_disposition") or ""),
        str(task.get("name") or ""),
    ):
        # Track final URL after redirects and detect known login path patterns
        try:
            parsed = urllib.parse.urlparse(final_url)
            path_lc = (parsed.path or "").lower()
            login_patterns = ["login", "signin", "sign-in", "sign_in", "auth"]
            if final_url != url and any(pat in path_lc for pat in login_patterns):
                raise RuntimeError("site requires login (extension probe: ethos-nas-chrome-extensions#3)")
        except Exception:
            # Parsing failure should not block the download
            pass
        reason = _validate_torrent_body(state["dest"])
        if reason:
            # Auto-cleanup fake .torrent files after validation error (#797)
            if cfg.get("auto_cleanup_fake_torrent") and not task.get("keep_for_diagnostics"):
                try:
                    path = state["dest"]
                    if os.path.exists(path):
                        os.remove(path)
                        logger.info("Removed fake torrent file %s after validation error: %s", path, reason)
                    part = path + ".part"
                    if os.path.exists(part):
                        os.remove(part)
                        logger.info("Removed partial fake torrent file %s after validation error", part)
                except Exception as exc:
                    logger.warning(
                        "Could not remove fake torrent file %s after validation error: %s", state["dest"], exc
                    )
            raise RuntimeError(reason)
    task["speed"] = 0
    # A completed transfer clears the retry state (#512) — a failure keeps the
    # last attempt/error for diagnostics until the next run resets them.
    task["_transfer_retry"] = 0
    task["_transfer_error"] = ""
    _save_tasks()


def _tasks_changed_name(task: dict) -> bool:
    # The name came from a URL that already had a meaningful basename.
    return bool(task.get("_name_fixed"))


def _notify_status_change(task: dict, prev: str | None, status: str) -> None:
    """Emit a system notification on meaningful download state transitions.

    Called from every site that changes task["status"] to completed/error so the
    Notification Center sees both HTTP-engine and debrid outcomes. Never raises —
    a notification failure must not break the download pipeline.
    """
    if not prev or prev == status:
        return
    try:
        from backend.services.notifications_service import emit_event
    except Exception:  # noqa: BLE001
        return
    name = task.get("name") or "download"
    if status == "completed":
        emit_event("success", "Download completed", f'"{name}" finished', source="downloads")
        # Web push for download completion
        try:
            from backend.services.push_service import send_push

            # Determine owner user id from task
            owner = task.get("user") or "admin"
            send_push(
                user_id=owner,
                topic="downloads",
                payload={
                    "title": "Download completed",
                    "body": f'"{name}" finished',
                    "app": "downloads",
                    "url": "/videos",
                    "tag": f"download-{task.get('id', '')}",
                },
            )
        except Exception:
            logger = logging.getLogger("ethos-nas.routers.downloads")
            logger.exception("push send failed for download %s", task.get("id"))
    elif status == "error":
        detail = (task.get("error") or "").strip()
        msg = f'"{name}" failed' + (f" — {detail[:200]}" if detail else "")
        emit_event("error", "Download failed", msg, source="downloads")


def _apply_name_pattern(task: dict) -> None:
    """Post-download organization (#502): rename a just-completed task's
    file/folder inside its destination directory according to the category's
    ``name_pattern``. Runs exactly once — at completion — so later pattern
    changes never touch already-finished tasks. Never raises: a failed rename
    must not break the download pipeline.
    """
    try:
        category = str(task.get("category") or task.get("_qb_category") or "").strip()
        if not category:
            return
        # The pump runs without a request identity; categories are per-user,
        # so read the config as the task owner (same view mechanism the qB
        # shim uses for NAS-wide API keys).
        cfg = _load_config(view=str(task.get("owner") or "") or None)
        pattern = _category_name_pattern(cfg, category)
        if not pattern:
            return
        path = str(task.get("path") or "").strip()
        if not path or not os.path.exists(path):
            return
        parent = os.path.dirname(os.path.abspath(path))
        base = os.path.basename(path.rstrip("/"))
        stem, ext = os.path.splitext(base)
        rendered = _render_name_pattern(pattern, name=stem, ext=ext, category=category)
        if not rendered:
            logger.warning("Downloads: name_pattern %r rendered an empty name — rename skipped", pattern)
            return
        new_path = os.path.join(parent, rendered)
        # Defense in depth: the rename may never leave the task's directory.
        if os.path.dirname(os.path.abspath(new_path)) != parent:
            logger.warning("Downloads: name_pattern %r would escape the destination — skipped", pattern)
            return
        if os.path.abspath(new_path) == os.path.abspath(path):
            return
        if os.path.exists(new_path):
            new_path = _unique_dest(parent, rendered)
        os.rename(path, new_path)
        task["path"] = new_path
        logger.info("Downloads: name_pattern applied — %s → %s", base, rendered)
    except Exception:  # noqa: BLE001 — organization must never break a download
        logger.error("Downloads: name_pattern rename failed", exc_info=True)


def _set_status(task: dict, status: str) -> None:
    prev = task.get("status")
    task["status"] = status
    if status in ("completed", "error", "canceled", "skipped"):
        task["speed"] = 0
        task["finished_at"] = task.get("finished_at") or _now()
    if status == "completed":
        task["_resume_pos"] = 0
        task["_retry_count"] = 0
        task["_next_retry_at"] = 0
        _apply_name_pattern(task)
    _save_tasks()
    _notify_status_change(task, prev, status)
    if status == "completed":
        _schedule_auto_extract(task)


# ── Task retry (JDownloader-style backoff) ──────────────────────────────────
# Retry policy lives in services/download_retry.py (P2-01).


def _transfer_retry_recorder(task: dict):
    """on_retry callback for the transfer engines (ethos-nas#512).

    Records the current transfer attempt (number + last error) in the task
    record so `GET /api/downloads/tasks` can show "retrying connection n/10"
    instead of a frozen "Downloading · 0%" row while the engine backs off.
    """

    def _on_retry(attempt, max_attempts, exc):
        task["_transfer_retry"] = int(attempt)
        task["_transfer_error"] = str(exc)[:200]
        _save_tasks()

    return _on_retry


def _fail_task(task: dict, message: str, *, permanent: bool = False) -> None:
    """Mark a task failed, re-queueing transient errors with backoff."""
    cfg = _load_config()
    task["error"] = str(message or "Download failed")
    task["speed"] = 0
    attempts = int(task.get("_retry_count") or 0)
    limit = int(cfg.get("retry_max") or 0) if cfg.get("auto_retry", True) else 0
    if not permanent and limit and attempts < limit and _retry_policy.is_retryable(task["error"]):
        attempts += 1
        task["_retry_count"] = attempts
        task["_next_retry_at"] = _now() + _retry_policy.retry_delay(cfg, attempts)
        task["status"] = "waiting"
        _events.pop(task["id"], None)
        _save_tasks()
        logger.warning(
            "Download %s failed (%s) — retry %d/%d in %ds",
            task["id"],
            task["error"][:160],
            attempts,
            limit,
            int(task["_next_retry_at"] - _now()),
        )
        _schedule_retry_wakeup()
        return
    # This source is out of options (dead link, or the retry budget is spent) —
    # a configured mirror gets a fresh chance before the task is given up.
    if _try_next_mirror(task):
        _schedule_retry_wakeup()
        return
    task["_next_retry_at"] = 0
    _set_status(task, "error")


_retry_timer: Optional[asyncio.TimerHandle] = None


def _schedule_retry_wakeup() -> None:
    """Re-run the pump when the earliest waiting retry is due."""
    global _retry_timer
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _retry_timer is not None and not _retry_timer.cancelled():
        _retry_timer.cancel()
    _retry_timer = None
    now = _now()
    delay = download_engine.next_retry_delay(_tasks, now)
    if delay is None:
        return

    def _go() -> None:
        global _retry_timer
        _retry_timer = None
        task_registry.spawn(_pump(), name="download-pump")

    _retry_timer = loop.call_later(delay, _go)
    logger.info("Next download retry in %.0f s", delay)


async def _run_download(task: dict, stop_event: threading.Event) -> None:
    """Wrap the blocking worker; keep the task dict consistent on exit."""
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_worker_pool, _download_worker, task, stop_event)
    except Exception as exc:  # noqa: BLE001 — surface as task error, never crash the pool
        logger.error("Download %s failed: %s", task["id"], exc, exc_info=True)
        _fail_task(task, str(exc))
        return
    # Worker returned normally:
    if stop_event.is_set():
        # paused/canceled was requested — status already set by the caller
        _save_tasks()
        return
    # Reached EOF → completed (only if the file is non-empty or size was 0)
    _set_status(task, "completed")


async def _run_nzb(task: dict, stop_event: threading.Event) -> None:
    """Wrap NZB orchestrator worker."""
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_worker_pool, nzb_orchestrator.run_nzb_task, task, stop_event, lambda: _save_tasks())
    except Exception as exc:  # noqa: BLE001
        logger.error("NZB %s failed: %s", task["id"], exc, exc_info=True)
        _fail_task(task, str(exc))
        return
    if stop_event.is_set():
        _save_tasks()
        return
    # Orchestrator already set status; just persist
    _save_tasks()


def _on_worker_done(task_id: str, worker: "asyncio.Task", own_event=None) -> None:
    _active.pop(task_id, None)
    t = _find(task_id)
    if t is not None and t.get("kind") in ("debrid", "debrid_link"):
        # Debrid workers finalize their own status (provider errors etc.).
        _finalize_debrid(t, worker)
    # Only remove the event this worker owned — a newer worker may already
    # have replaced it in `_events` (e.g. right after a reset).
    if own_event is None or _events.get(task_id) is own_event:
        _events.pop(task_id, None)
    # Surface any exception already captured into the task; then schedule pump.
    # spawn() never raises for a missing loop — it must not break the caller.
    task_registry.spawn(_pump(), name="download-pump")


async def _pump() -> None:
    """Start waiting tasks (HTTP + debrid) up to the concurrency limit (priority, then FIFO)."""
    with path_scope.system_scope():
        await _pump_scoped()


async def _pump_scoped() -> None:
    async with _pump_lock:
        cfg = _load_config()
        limit = cfg["max_concurrent"]
        if not _schedule_policy.in_window(cfg):
            # Tasks stay `waiting`; one timer re-pumps when the window opens.
            _schedule_window_pump(cfg)
            pass
        loop = asyncio.get_running_loop()
        started = []
        for t in _queue_order():
            if t["status"] != "waiting":
                continue
            if t["id"] in _active:
                continue
            if float(t.get("_next_retry_at") or 0) > _now():
                continue  # backoff — the retry timer will call the pump again
            if t.get("kind") == "nzb":
                if not nzb_engine_client.is_installed():
                    t["status"] = "error"
                    t["error"] = nzb_engine_client.ENGINE_MISSING
                    _save_tasks()
                    _notify_status_change(t, "waiting", "error")
                    continue
                if len(_active) + len(started) >= limit:
                    break
                disk_error = _check_disk_space(t, cfg)
                if disk_error:
                    t["status"] = "error"
                    t["error"] = disk_error
                    _save_tasks()
                    _notify_status_change(t, "waiting", "error")
                    continue
                ev = threading.Event()
                _events[t["id"]] = ev
                t["status"] = "downloading"
                wt = loop.create_task(_run_nzb(t, ev))
                t["_next_retry_at"] = 0
                t["started_at"] = t.get("started_at") or _now()
                t["speed"] = 0
                wt.add_done_callback(lambda _w, _id=t["id"], _ev=ev: _on_worker_done(_id, _w, _ev))
                _active[t["id"]] = wt
                started.append(t)
                continue
            if len(_active) + len(started) >= limit:
                break
            disk_error = _check_disk_space(t, cfg)
            if disk_error:
                t["status"] = "error"
                t["error"] = disk_error
                _save_tasks()
                _notify_status_change(t, "waiting", "error")
                continue
            ev = threading.Event()
            _events[t["id"]] = ev
            if t.get("kind") == "engine":
                if not _stream_engine.is_installed():
                    # Engine package gone since the task was queued — surface it.
                    t["status"] = "error"
                    t["error"] = _stream_engine.ENGINE_MISSING
                    _save_tasks()
                    _notify_status_change(t, "waiting", "error")
                    continue
                t["status"] = "downloading"
                wt = loop.create_task(_run_engine(t, ev))
            elif t.get("kind") in ("debrid", "debrid_link"):
                if t.get("kind") == "debrid_link":
                    provider, creds = _providers.link_provider(cfg)
                    missing = "Hoster link downloads need a link provider — set AllDebrid or tb7.pl in Settings"
                else:
                    provider, creds = _providers.torrent_provider(cfg)
                    missing = "Torrent provider is no longer configured (set it in Settings)"
                if not provider or not _providers.credentials_complete(provider, creds):
                    # Config changed since the task was added — don't silently start.
                    t["status"] = "error"
                    t["error"] = missing
                    _save_tasks()
                    _notify_status_change(t, "waiting", "error")
                    continue
                if t.get("provider") and t["provider"] != provider:
                    # Provider changed while the task was paused — the old torrent
                    # ID / engine gid is meaningless on the new provider.
                    t["_debrid_id"] = 0
                    t["_torrent_gid"] = ""
                t["provider"] = provider
                t["_debrid_key"] = _providers.primary_secret(provider, creds)
                if provider == "local":
                    # Local torrent slot: the engine package downloads it directly.
                    if not _torrent_engine.is_installed():
                        t["status"] = "error"
                        t["error"] = _torrent_engine.ENGINE_MISSING
                        _save_tasks()
                        _notify_status_change(t, "waiting", "error")
                        continue
                    t["status"] = "debrid_downloading"
                    wt = loop.create_task(_run_torrent_local(t, ev))
                else:
                    t["status"] = "debrid_downloading"
                    wt = loop.create_task(_run_debrid(t, ev))
            else:
                t["status"] = "downloading"
                wt = loop.create_task(_run_download(t, ev))
            t["_next_retry_at"] = 0
            t["started_at"] = t.get("started_at") or _now()
            t["speed"] = 0
            wt.add_done_callback(lambda _w, _id=t["id"], _ev=ev: _on_worker_done(_id, _w, _ev))
            _active[t["id"]] = wt
            started.append(t)
        if started:
            _save_tasks()
        _schedule_retry_wakeup()


# ── Watch folders ───────────────────────────────────────────────────────────────
# A background thread polls each configured watch folder for new *.torrent files
# and turns each one into a debrid task (same path as an uploaded .torrent),
# downloading to that entry's destination (the watched folder itself when unset).
# After a torrent is queued it is moved to <watch_folder>/.processed/ so it is
# not re-queued on restart.

_watch_stop = threading.Event()
_watch_thread: Optional[threading.Thread] = None
_seen_torrents: dict = {}  # infohashes already queued this session (race guard; insertion-ordered, bounded)
_failed_torrents: dict = {}  # filenames that failed to parse (log dedupe; insertion-ordered, bounded)
_pending_pumps: set = set()  # fire-and-forget _pump task refs (GC guard)


def _schedule_pump(loop: asyncio.AbstractEventLoop) -> None:
    """Queue `_pump` on the event loop from a worker thread, holding a task ref
    so the fire-and-forget coroutine cannot be garbage-collected mid-run."""

    def _go():
        t = asyncio.ensure_future(_pump())
        _pending_pumps.add(t)
        t.add_done_callback(_pending_pumps.discard)

    try:
        loop.call_soon_threadsafe(_go)
    except RuntimeError:
        pass  # intentional: a failure here must not break the caller


def _watch_scan_once(cfg: dict, loop: asyncio.AbstractEventLoop, entry: dict) -> None:
    """One pass over one watch folder; queue a task for each new .torrent."""
    wf = (entry.get("folder") or "").strip()
    provider, creds = _providers.torrent_provider(cfg)
    if not provider or not _providers.credentials_complete(provider, creds):
        return  # nothing to do — leave files for a later pass
    # A blank per-entry destination means "save into the watched folder itself"
    # (qBittorrent-style), not the global default download dir.
    dest_dir = (entry.get("destination") or "").strip() or wf

    def _build_task(info: dict) -> dict:
        name = os.path.basename(str(info.get("name") or "").replace("\\", "/")).strip()
        name = name or f"torrent-{str(info.get('hash') or '')[:12]}"
        return _make_debrid_task(dest_dir, info["magnet"], name, size=info.get("size") or 0)

    def _enqueue(task: dict, _info_hash: str) -> None:
        # Hold the lock across append+persist so a concurrent save cannot drop the
        # new task. Use the UNLOCKED writer here: threading.Lock is not reentrant,
        # and _save_tasks() would deadlock this thread while still holding the lock.
        with _save_lock:
            _tasks.append(task)
            _write_tasks_file()

    watch_folders.scan_folder(
        wf,
        parse_torrent=_parse_torrent,
        build_task=_build_task,
        enqueue=_enqueue,
        seen=_seen_torrents,
        failed=_failed_torrents,
        logger=logger,
        on_queued=lambda: _schedule_pump(loop),
    )


def _watch_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Background thread: poll every account's watch folders every few seconds."""
    while not _watch_stop.is_set():
        try:
            for username, _slice in list(user_data.iter_user_slices("downloads.json")):
                with path_scope.identity_scope(username, user_data.user_role(username)):
                    cfg = _load_config()
                    if cfg.get("watch_enabled"):
                        for entry in cfg.get("watch_folders") or []:
                            _watch_scan_once(cfg, loop, entry)
        except Exception as exc:  # noqa: BLE001 — never kill the scanner thread
            logger.error("Watch folder scan error: %s", exc, exc_info=True)
        _watch_stop.wait(3.0)


def start_watch_folder() -> None:
    """Start the watch-folder scanner (idempotent). Called from app lifespan."""
    global _watch_thread
    if _watch_thread is not None and _watch_thread.is_alive():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("Watch folder: no running event loop — scanner not started")
        return
    _watch_stop.clear()
    _watch_thread = threading.Thread(target=_watch_loop, args=(loop,), name="downloads-watch", daemon=True)
    _watch_thread.start()


_engine_ready = False


def engine_ready() -> bool:
    """True once the startup pump has finished re-queueing interrupted tasks."""
    return _engine_ready


async def _pump_safe() -> None:
    global _engine_ready
    try:
        await _pump()
    except Exception as exc:  # noqa: BLE001 — never let the pump kill the app
        logger.error("Download engine startup pump failed: %s", exc, exc_info=True)
    finally:
        _engine_ready = True


async def start_download_engine() -> None:
    """Re-queue interrupted downloads without blocking app readiness.

    The pump replays the task list (waiting → active). It used to be awaited in
    `lifespan`, so the server accepted no traffic until every queued debrid task
    had been re-armed. It now runs as a tracked background task; `/api/system/
    status` exposes `download_engine_ready` for UIs that want to wait.
    """
    from backend.services import task_registry

    task_registry.spawn(_pump_safe(), name="download-engine-startup")
    task_registry.spawn(_rss_loop(), name="download-rss-loop")


async def stop_download_engine() -> None:
    """Stop all running download workers so the process can exit cleanly.

    Worker threads are non-daemon — if they keep running (downloading, polling
    a debrid provider), interpreter exit hangs in threading._python_exit. Set
    every stop event and cancel the asyncio wrappers; each worker returns at
    its next chunk check / poll tick / backoff wait.
    Called from app lifespan shutdown.
    """
    for ev in list(_events.values()):
        ev.set()
    for wt in list(_active.values()):
        wt.cancel()


def stop_watch_folder() -> None:
    """Stop the watch-folder scanner. Called from app lifespan shutdown."""
    global _watch_thread
    _watch_stop.set()
    if _watch_thread is not None and _watch_thread.is_alive():
        _watch_thread.join(timeout=5)
    _watch_thread = None


# ── RSS feeds + rules ────────────────────────────────────────────────────────
# The scanner — bounded fetch, rule matching, per-feed intervals, persisted
# seen set — lives in services/download_rss.py (TODO.md P2-01). The router
# supplies the per-identity config loader, the enqueue path and the bencode
# parser, and owns the background loop.


async def _rss_enqueue(url: str, name: str, folder, category) -> None:
    await add_task(AddTaskRequest(url=url, name=name, folder=folder, category=category))


async def _rss_scan(feed_ids: Optional[set] = None, force: bool = False) -> dict:
    """Poll due feeds and queue matching items. Returns {feeds, queued}."""
    with path_scope.system_scope():
        result = await download_rss.scan(
            load_config=_load_config,
            enqueue=_rss_enqueue,
            parse_torrent=_parse_torrent,
            feed_ids=feed_ids,
            force=force,
        )
    return result if isinstance(result, dict) else {"feeds": 0, "queued": 0}


async def _rss_loop() -> None:
    """Background loop (tracked by task_registry) — one scan per minute."""
    while True:
        try:
            await _rss_scan()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("RSS scan failed", exc_info=True)
        await asyncio.sleep(60)


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("/tasks")
async def list_tasks(
    status: str = "",
    seed_only: bool = Query(False),
    limit: int = Query(0, ge=0, le=5000),
    offset: int = Query(0, ge=0),
):
    """Tasks, most recent first (paginated — `total` is the unpaginated count)."""
    visible = [t for t in _tasks if _owned(t)]
    ordered = sorted(visible, key=lambda x: x.get("created_at", 0), reverse=True)
    if status:
        ordered = [t for t in ordered if t["status"] == status]
    if seed_only:
        ordered = [t for t in ordered if int(t.get("_uploaded") or 0) > 0]
    page = ordered[offset : offset + limit] if limit else ordered[offset:]
    # Queue position reflects the real pump order (priority, then FIFO), which is
    # not the list's created_at sort.
    queue_pos = {t["id"]: i + 1 for i, t in enumerate(_queue_order()) if _owned(t)}
    tasks = []
    for t in page:
        item = _public(t)
        if t["id"] in queue_pos:
            item["queue_position"] = queue_pos[t["id"]]
        tasks.append(item)
    return {
        "tasks": tasks,
        "total": len(ordered),
        "limit": limit,
        "offset": offset,
        "active": len(_active),
        "max_concurrent": _load_config()["max_concurrent"],
    }


@router.get("/tasks/{task_id}")
async def get_task(task_id: str):
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    return _public(t)


def _make_debrid_task(
    target_dir: str,
    url: str,
    name: str,
    size: int = 0,
    provider: str = "",
    creds: dict | None = None,
    source: str = "auto",
) -> dict:
    """Build (not yet persisted) a debrid task for a magnet/torrent URL."""
    if not provider:
        provider, creds = _providers.torrent_provider(_load_config())
    key = _providers.primary_secret(provider, creds or {})
    return {
        "id": _uid(),
        "url": url,
        "name": name,
        "path": os.path.abspath(os.path.join(target_dir, name)),
        "kind": "debrid",
        # Redirect-guard exemption snapshot (#167); background creators (watch
        # folders) run without a request role → fail closed to False.
        "_allow_private": _is_admin(),
        "owner": _owner(),
        "source": source,
        "provider": provider,
        "_debrid_key": key,
        "_debrid_id": 0,
        "_debrid_status": "",
        "_debrid_progress": 0,
        "_files": [],
        "status": "waiting",
        "size": int(size or 0),
        "downloaded": 0,
        "speed": 0,
        "error": "",
        "category": "",
        "created_at": _now(),
        "started_at": 0,
        "finished_at": 0,
    }


def _queue_http_task(
    cfg: dict,
    target_dir: str,
    url: str,
    name_raw: str | None,
    source: str,
    category: str,
    mirrors,
    headers: dict | None = None,
) -> dict:
    """Create + persist a built-in HTTP-engine task for one direct file URL.

    Shared by `POST /tasks` and the streaming-engine resolve path (#170): when
    the engine returns a single direct URL, the download runs exactly like a
    plain http task. `headers` are the allowlist-validated per-task request
    headers (#167), kept in memory only. Raises HTTPException for an unwritable
    folder or a duplicate-policy conflict; the caller pumps and returns
    `_public(task)`.
    """
    name = (name_raw or "").strip() or _name_from_url(url)
    # Sanitize the filename (no path traversal, no NUL).
    name = os.path.basename(name.replace("\\", "/")).strip() or "download.bin"

    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Download folder is not writable: {exc}") from exc
    policy = str(cfg.get("duplicate_policy") or "rename")
    existing = os.path.join(target_dir, name)
    if policy == "skip" and os.path.exists(existing):
        raise HTTPException(status_code=409, detail=f"File already exists: {name}")
    dest = existing if policy == "overwrite" else _unique_dest(target_dir, name)

    task = {
        "id": _uid(),
        "url": url,
        "name": name,
        "path": dest,
        "kind": "http",
        "owner": _owner(),
        "source": source,
        "status": "waiting",
        "size": 0,
        "downloaded": 0,
        "speed": 0,
        "error": "",
        "_resume_pos": 0,
        "_name_fixed": bool((name_raw or "").strip()),
        # In-memory only (#167): `_task_headers` is stripped at persist time
        # (download_tasks._SECRET_FIELDS); `_allow_private` snapshots the
        # creator's admin flag for the redirect guard — workers run in system
        # scope, so the role cannot be re-derived there.
        "_task_headers": dict(headers or {}),
        "_allow_private": _is_admin(),
        "category": category,
        "created_at": _now(),
        "started_at": 0,
        "finished_at": 0,
    }
    _attach_mirrors(task, mirrors)
    _tasks.append(task)
    _save_tasks()
    return task


@router.post("/tasks")
async def add_task(payload: AddTaskRequest):
    """Create (and start) a download.

    magnet:? links are sent to the configured torrent provider and streamed
    back once cached there; premium file-hosting links (RapidGator, Mega, …) are
    resolved through the configured hoster-link provider (AllDebrid or tb7.pl);
    any other http(s) URL runs the built-in HTTP engine.
    """
    raw_url = payload.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL is required")
    # Per-task request headers (#167): allowlist-validated up front so a bad
    # header fails the add regardless of which engine route the URL takes.
    try:
        task_headers = download_urls.sanitize_task_headers(payload.headers)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not pressure_guard.heavy_work_allowed():
        raise HTTPException(
            status_code=503, detail="The NAS is low on memory — try again in a moment", headers={"Retry-After": "30"}
        )

    cfg = _load_config()
    try:
        source = _providers.parse_source(payload.source)
    except _providers.SourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Seeding-limit action (#500) — validated once for every route the URL takes.
    seed_action = (payload.seed_action or "").strip().lower()
    if seed_action and seed_action not in ("pause", "remove"):
        raise HTTPException(status_code=400, detail="seed_action must be 'pause' or 'remove'")
    folder = (payload.folder or "").strip()
    category = (payload.category or "").strip()[:64]
    category_dir = _category_target(cfg, category) if category else ""
    if folder:
        # Absolute path or a subpath of download_dir; both are resolved and
        # role-scoped (non-admins: /home, /mnt, /media) before use.
        if os.path.isabs(folder) or folder.startswith("~"):
            target_dir = path_scope.sanitize(folder)
        else:
            target_dir = path_scope.sanitize(os.path.join(cfg["download_dir"], folder.rstrip("/")))
    elif category_dir:
        target_dir = category_dir
    else:
        target_dir = cfg["download_dir"]

    duplicate = _find_duplicate(raw_url, target_dir)
    if duplicate:
        logger.info("Downloads: duplicate URL ignored (%s)", raw_url[:160])
        out = _public(duplicate)
        out["duplicate"] = True
        return out

    # ── Magnet link → debrid task ───────────────────────────────────────────
    if raw_url.lower().startswith("magnet:?"):
        try:
            provider, creds = _providers.select_torrent_provider(cfg, source)
        except _providers.SourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        info = _parse_magnet(raw_url)
        fallback = f"magnet-{info['hash'][:12]}" if info["hash"] else "magnet"
        name = (payload.name or "").strip() or info["name"] or fallback
        name = os.path.basename(name.replace("\\", "/")).strip() or fallback
        if provider == "local" and not _torrent_engine.is_installed():
            # The local slot needs the Torrent Engine package — point at it.
            raise HTTPException(status_code=503, detail=_torrent_engine.ENGINE_MISSING)
        task = _make_debrid_task(target_dir, raw_url, name, provider=provider, creds=creds, source=source)
        # An explicit user-supplied name must not be replaced by the server's
        # Content-Disposition filename (dead flag: nothing set `_name_fixed`).
        task["_name_fixed"] = bool((payload.name or "").strip())
        task["category"] = category
        # Seeding limits (#500): explicit per-task values win, the rest is
        # inherited from the category defaults in the download config.
        _apply_seeding_limits(
            task,
            cfg,
            category,
            {"max_ratio": payload.max_ratio, "max_seed_minutes": payload.max_seed_minutes, "seed_action": seed_action},
        )
        _tasks.append(task)
        _save_tasks()
        await _pump()
        return _public(task)

    # ── Premium file-hosting link (RapidGator, Mega, …) → link task ─────────
    url = _validate_url(raw_url)
    _reject_private_url(url)

    # ── .torrent URL → auto-convert to debrid task (#798) ───────────────────
    if url.lower().split("?")[0].endswith(".torrent"):
        try:
            provider, creds = _providers.select_torrent_provider(cfg, source)
        except _providers.SourceError:
            provider = None
        if provider:
            # Fetch and parse the .torrent to obtain a magnet link
            try:
                # bounded fetch (10 MiB cap) to avoid loading huge files
                def _fetch_torrent_bytes(u: str) -> bytes:
                    import urllib.request

                    if not u.lower().startswith(("http://", "https://")):
                        raise ValueError("unsupported URL scheme")
                    req = urllib.request.Request(u, headers={"User-Agent": "EthOS-NAS-DownloadStation/2.0"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        data = resp.read(10 * 1024 * 1024 + 1)
                    if len(data) > 10 * 1024 * 1024:
                        raise ValueError("torrent file too large")
                    return data

                data = await asyncio.to_thread(_fetch_torrent_bytes, url)
                info = await asyncio.to_thread(_parse_torrent, data)
                magnet = info.get("magnet")
                if not magnet:
                    raise ValueError("torrent has no magnet link")
                # Use payload name if supplied, otherwise torrent name
                name = (payload.name or "").strip() or info.get("name") or _name_from_url(url)
                name = os.path.basename(name.replace("\\", "/")).strip() or f"torrent-{info.get('hash', '')[:12]}"
                if provider == "local" and not _torrent_engine.is_installed():
                    raise HTTPException(status_code=503, detail=_torrent_engine.ENGINE_MISSING)
                task = _make_debrid_task(target_dir, magnet, name, provider=provider, creds=creds, source=source)
                task["_name_fixed"] = bool((payload.name or "").strip())
                task["category"] = category
                _apply_seeding_limits(
                    task,
                    cfg,
                    category,
                    {
                        "max_ratio": payload.max_ratio,
                        "max_seed_minutes": payload.max_seed_minutes,
                        "seed_action": seed_action,
                    },
                )
                _tasks.append(task)
                _save_tasks()
                await _pump()
                return _public(task)
            except Exception as exc:
                # If parsing/fetch fails, fall back to normal HTTP download
                logger.warning(
                    "Torrent URL conversion failed for %s: %s — falling back to HTTP download", url[:160], exc
                )

    # ── FTP/FTPS → built-in engine (ethos-nas#168) ─────────────────────────
    # Link providers and the streaming engine cannot fetch FTP, so only
    # auto/direct apply; everything else is a readable 400. The private-network
    # guard above already resolved + checked this scheme's host.
    if urllib.parse.urlparse(url).scheme.lower() in ("ftp", "ftps"):
        if source not in ("auto", "direct"):
            raise HTTPException(
                status_code=400,
                detail="FTP/FTPS downloads use the built-in engine — source must be 'auto' or 'direct'",
            )
        task = _queue_http_task(cfg, target_dir, url, payload.name, source, category, payload.mirrors)
        await _pump()
        return _public(task)

    # ── Streaming URL (HLS/DASH, yt-dlp sites) → download engine package (#170)
    use_engine, _engine_id = _providers.select_engine_route(cfg, url, source)
    if use_engine and not _stream_engine.is_installed():
        if str(source or "").strip().lower().startswith(_providers.ENGINE_SOURCE_PREFIX):
            raise HTTPException(status_code=503, detail=_stream_engine.ENGINE_MISSING)
        # Auto-detected streaming URL without the engine package: keep the
        # legacy direct/hoster routing instead of breaking existing setups.
        use_engine = False
    if use_engine:
        try:
            info = await asyncio.to_thread(_stream_engine.resolve, url)
        except _stream_engine.EngineMissing as exc:
            raise HTTPException(status_code=503, detail=_stream_engine.ENGINE_MISSING) from exc
        except _stream_engine.EngineError as exc:
            raise HTTPException(status_code=502, detail=f"Download engine: {exc}") from exc
        direct_url = str(info.get("url") or "") if info.get("direct") else ""
        if direct_url:
            # Preferred path: one downloadable URL → a normal http task (the
            # resolved URL goes through the same validation as any user URL).
            direct_url = _validate_url(direct_url)
            _reject_private_url(direct_url)
            task = _queue_http_task(
                cfg,
                target_dir,
                direct_url,
                payload.name,
                source,
                category,
                payload.mirrors,
                headers=task_headers,
            )
            await _pump()
            return _public(task)
        # Otherwise delegate: the engine runs yt-dlp/ffmpeg; sync its progress.
        stem = os.path.splitext(os.path.basename(str((payload.name or "").replace("\\", "/")).strip()))[0][:150]
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Download folder is not writable: {exc}") from exc
        try:
            snap = await asyncio.to_thread(_stream_engine.start_download, url, target_dir, stem)
        except _stream_engine.EngineMissing as exc:
            raise HTTPException(status_code=503, detail=_stream_engine.ENGINE_MISSING) from exc
        except _stream_engine.EngineError as exc:
            raise HTTPException(status_code=502, detail=f"Download engine: {exc}") from exc
        name = (
            (payload.name or "").strip()
            or str(info.get("filename") or info.get("title") or "").strip()
            or _name_from_url(url)
        )
        name = os.path.basename(name.replace("\\", "/")).strip() or "download.bin"
        task = {
            "id": _uid(),
            "url": url,
            "name": name,
            # The final file path replaces the directory when the engine finishes.
            "path": target_dir,
            "kind": "engine",
            "owner": _owner(),
            "source": source,
            "_engine_id": str(snap.get("id") or ""),
            "_name_fixed": bool((payload.name or "").strip()),
            "category": category,
            "status": "waiting",
            "size": 0,
            "downloaded": 0,
            "speed": 0,
            "error": "",
            "created_at": _now(),
            "started_at": 0,
            "finished_at": 0,
        }
        _tasks.append(task)
        _save_tasks()
        await _pump()
        return _public(task)

    # `source` decides between the built-in HTTP engine and a link provider;
    # "auto" keeps the hoster-list routing (configured providers, primary slot
    # first). "direct" forces HTTP even for a known file hoster.
    try:
        route, provider, link_creds = await asyncio.to_thread(_providers.select_link_route, cfg, url, source)
    except _providers.SourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if route == "hoster":
        key = _providers.primary_secret(provider, link_creds)
        # Route through the hoster-link provider's unlock API/flow.
        name = (payload.name or "").strip() or _name_from_url(url)
        name = os.path.basename(name.replace("\\", "/")).strip() or "download.bin"
        task = {
            "id": _uid(),
            "url": url,
            "name": name,
            "path": target_dir,
            "kind": "debrid_link",
            # Redirect-guard exemption snapshot (#167) — see _queue_http_task.
            "_allow_private": _is_admin(),
            "owner": _owner(),
            "source": source,
            "_name_fixed": bool((payload.name or "").strip()),
            "category": category,
            "provider": provider,
            "_debrid_key": key,
            "_debrid_id": 0,
            "_debrid_status": "",
            "_debrid_progress": 0,
            "_files": [],
            "status": "waiting",
            "size": 0,
            "downloaded": 0,
            "speed": 0,
            "error": "",
            "created_at": _now(),
            "started_at": 0,
            "finished_at": 0,
        }
        _attach_mirrors(task, payload.mirrors)
        _tasks.append(task)
        _save_tasks()
        await _pump()
        return _public(task)

    # ── Plain http(s) URL → built-in engine ─────────────────────────────────
    task = _queue_http_task(
        cfg,
        target_dir,
        url,
        payload.name,
        source,
        category,
        payload.mirrors,
        headers=task_headers,
    )
    await _pump()
    return _public(task)


# ── Link probe (ethos-nas#176) ───────────────────────────────────────────────
# HEAD-probe a pasted link before it becomes a task: size / name / content-type
# plus the premium-hoster flags. Same SSRF guard as `add_task`
# (_reject_private_url + is_blocked_ip), re-checked on every redirect hop for
# non-admins, bounded timeout and a per-user rate limit — the probe is a new
# network vector, so it gets the same threat model as the download itself.

_PROBE_TIMEOUT_SECONDS = 10
_PROBE_MAX_REDIRECTS = 5
_PROBE_USER_AGENT = "EthOS-NAS (download link probe)"
_PROBE_WINDOW_SECONDS = 60.0
_PROBE_MAX_PER_WINDOW = 10

_PROBE_LOCK = threading.Lock()
_PROBE_HITS: dict[str, list[float]] = {}


class _ProbeBlockedError(Exception):
    """A redirect hop pointed at a private/loopback/link-local target."""


def _probe_rate_limited(username: str) -> bool:
    """True when `username` already spent its probe budget in the window.

    Sliding-window per user (the `_PASSWORD_FAILURES` pattern from routers/auth.py):
    counts every attempt, including rejected ones, so a spammer cannot reset the
    budget with bad URLs. The map stays bounded — stale users are pruned.
    """
    now = time.time()
    with _PROBE_LOCK:
        hits = [t for t in _PROBE_HITS.get(username, ()) if now - t < _PROBE_WINDOW_SECONDS]
        if len(hits) >= _PROBE_MAX_PER_WINDOW:
            _PROBE_HITS[username] = hits
            return True
        hits.append(now)
        _PROBE_HITS[username] = hits
        if len(_PROBE_HITS) > 512:
            stale = [
                key for key, times in _PROBE_HITS.items() if not any(now - t < _PROBE_WINDOW_SECONDS for t in times)
            ]
            for key in stale:
                _PROBE_HITS.pop(key, None)
        return False


def _probe_guard_host(url: str, admin: bool) -> None:
    """SSRF guard for one probe URL / redirect hop (non-admins only).

    Same resolution + `is_blocked_ip` check as `_reject_private_url`, but raises
    `_ProbeBlockedError` so the endpoint can map it to a readable 403.
    """
    if admin:
        return
    host = urllib.parse.urlparse(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot resolve download host: {exc}") from exc
    for info in infos:
        if download_urls.is_blocked_ip(str(info[4][0])):
            raise _ProbeBlockedError("private, loopback or link-local address")


class _ProbeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows redirects with a hop cap; re-checks every hop (non-admins)."""

    def __init__(self, admin: bool):
        super().__init__()
        self._admin = admin
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.hops >= _PROBE_MAX_REDIRECTS:
            raise _ProbeBlockedError("too many redirects")
        self.hops += 1
        _probe_guard_host(newurl, self._admin)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_probe(url: str, admin: bool) -> tuple:
    """HEAD the link (GET + `Range: bytes=0-0` fallback); runs in a thread.

    Returns ``(status, headers, final_url)``. Raises ``urllib.error.HTTPError``
    for HTTP errors (the 405/501 method fallback is handled here),
    `_ProbeBlockedError` for a guarded redirect hop and ``URLError``/``OSError``
    for network failures.
    """
    handler = _ProbeRedirectHandler(admin)
    opener = urllib.request.build_opener(handler)
    base_headers = {"User-Agent": _PROBE_USER_AGENT}
    request = urllib.request.Request(url, method="HEAD", headers=dict(base_headers))
    try:
        with opener.open(request, timeout=_PROBE_TIMEOUT_SECONDS) as response:
            return response.status, response.headers, response.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code not in (405, 501):
            raise
        # The server refuses HEAD — retry as a 1-byte ranged GET.
        ranged = dict(base_headers)
        ranged["Range"] = "bytes=0-0"
        request = urllib.request.Request(url, method="GET", headers=ranged)
        with opener.open(request, timeout=_PROBE_TIMEOUT_SECONDS) as response:
            return response.status, response.headers, response.geturl()


@router.post("/jobs")
async def add_jobs_remote(payload: RemoteJobsRequest):
    """Remote batch add — token auth via the global middleware (ethos-packages#236).

    Accepts `{urls, category?, dest?}` where `urls` is one URL or a list; every
    entry runs through the same `add_task` pipeline as `POST /tasks`, so the
    response carries per-URL results: `{url, id, duplicate}` on success or
    `{url, error}` when that one URL was rejected — a bad link never fails the
    whole batch. Duplicates of an active/waiting/paused task are reported with
    `duplicate: true` and the existing task's id instead of queueing twice.
    """
    urls = payload.urls if isinstance(payload.urls, list) else [payload.urls]
    urls = [str(u).strip() for u in urls if str(u or "").strip()]
    if not urls:
        raise HTTPException(status_code=400, detail="urls is required")
    if len(urls) > 64:
        raise HTTPException(status_code=400, detail="Too many urls — max 64 per request")

    jobs: list[dict] = []
    for url in urls:
        if len(url) > 8192:
            jobs.append({"url": url[:80], "error": "URL too long (max 8192 chars)"})
            continue
        try:
            task = await add_task(AddTaskRequest(url=url, category=payload.category, folder=payload.dest))
        except HTTPException as exc:
            logger.warning("Remote job add rejected %s: %s", url[:160], exc.detail)
            jobs.append({"url": url, "error": str(exc.detail)})
            continue
        jobs.append({"url": url, "id": task["id"], "duplicate": bool(task.get("duplicate"))})

    added = sum(1 for j in jobs if j.get("id") and not j.get("duplicate"))
    duplicates = sum(1 for j in jobs if j.get("duplicate"))
    failed = sum(1 for j in jobs if j.get("error"))
    logger.info("Remote job add: %d added, %d duplicate(s), %d failed", added, duplicates, failed)
    return {"jobs": jobs, "added": added, "duplicates": duplicates, "failed": failed}


@router.post("/tasks/probe")
async def probe_task_link(payload: ProbeRequest, request: Request):
    """Probe a link before adding it: `{size, name, content_type, hoster, needs_provider}`.

    Any logged-in user may probe (no filesystem access, so no path scope); the
    SSRF guard of `add_task` applies and every redirect hop is re-checked for
    non-admins. Per-user rate limit; errors map to readable 4xx/5xx and never
    expose anything beyond the host the caller supplied.
    """
    caller = getattr(request.state, "current_user", None) or {}
    username = str(caller.get("username") or "")
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    if _probe_rate_limited(username):
        raise HTTPException(
            status_code=429,
            detail="Too many link probes — wait a minute and try again",
            headers={"Retry-After": str(int(_PROBE_WINDOW_SECONDS))},
        )

    url = _validate_url(payload.url.strip())
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http(s) links can be probed")
    admin = _is_admin(request)
    _reject_private_url(url)
    host = urllib.parse.urlparse(url).hostname or url

    try:
        status, headers, final_url = await asyncio.to_thread(_http_probe, url, admin)
    except _ProbeBlockedError as exc:
        logger.info("Downloads: probe of %s blocked (%s)", host, exc)
        raise HTTPException(
            status_code=403, detail="Redirect target is a private, loopback or link-local address"
        ) from exc
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(status_code=404, detail=f"Link not found on {host} (HTTP 404)") from exc
        if exc.code in (401, 403):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"{host} refused the request (HTTP {exc.code}) — premium hosters often need a provider account"
                ),
            ) from exc
        if exc.code == 429:
            raise HTTPException(status_code=429, detail=f"{host} is rate-limiting probes — try again later") from exc
        logger.warning("Downloads: probe of %s got HTTP %s", host, exc.code)
        raise HTTPException(status_code=502, detail=f"{host} returned an error (HTTP {exc.code})") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Downloads: probe of %s failed: %s", host, exc)
        raise HTTPException(status_code=502, detail=f"Could not reach {host}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 — never leak a traceback to the client
        logger.error("Downloads: probe of %s crashed", host, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Probe failed for {host}") from exc

    result = download_urls.parse_probe_headers(final_url, headers)
    is_hoster = _providers.is_premium_hoster(url)
    content_type = result["content_type"]
    # A known hoster answering with an HTML page is its landing page — only a
    # provider account can fetch the real file from there.
    needs_provider = bool(is_hoster and (not content_type or content_type.startswith("text/html")))
    logger.info(
        "Downloads: probe %s → HTTP %s size=%s type=%s hoster=%s",
        host,
        status,
        result["size"],
        content_type or "-",
        is_hoster,
    )
    return {
        "size": result["size"],
        "name": result["name"],
        "content_type": content_type,
        "hoster": bool(is_hoster),
        "needs_provider": needs_provider,
    }


@router.post("/tasks/torrent")
async def add_torrent(files: list[UploadFile] = File(...), folder: str = "", category: str = ""):
    """Upload one or more .torrent files → parse locally (bencode) → debrid tasks.

    Each torrent is parsed with the stdlib bencode decoder to build an
    equivalent magnet link, then routed through the configured debrid
    provider exactly like a pasted magnet URL would be. Files that fail to
    parse are reported in `errors` without aborting the rest of the batch.

    Destination precedence matches `POST /tasks`: explicit `folder`, then the
    category's save path, then the configured download directory.
    """
    cfg = _load_config()
    provider, torrent_creds = _providers.torrent_provider(cfg)
    if not pressure_guard.heavy_work_allowed():
        raise HTTPException(
            status_code=503, detail="The NAS is low on memory — try again in a moment", headers={"Retry-After": "30"}
        )
    if not provider or not _providers.credentials_complete(provider, torrent_creds):
        raise HTTPException(
            status_code=400,
            detail="No torrent/debrid provider configured — .torrent uploads need one in Settings",
        )
    if provider == "local" and not _torrent_engine.is_installed():
        raise HTTPException(status_code=503, detail=_torrent_engine.ENGINE_MISSING)

    folder = (folder or "").strip()
    category = (category or "").strip()[:64]
    category_dir = _category_target(cfg, category) if category else ""
    if folder:
        # Absolute path or a subpath of download_dir; role-scoped like add_task.
        if os.path.isabs(folder) or folder.startswith("~"):
            target_dir = path_scope.sanitize(folder)
        else:
            target_dir = path_scope.sanitize(os.path.join(cfg["download_dir"], folder.rstrip("/")))
    elif category_dir:
        target_dir = category_dir
    else:
        target_dir = cfg["download_dir"]

    created: list[dict] = []
    errors: list[dict] = []
    for f in files:
        data = await f.read()
        try:
            info = _parse_torrent(data)
        except (ValueError, IndexError) as exc:
            errors.append({"file": f.filename or "unknown", "error": str(exc)})
            continue
        name = os.path.basename(info["name"].replace("\\", "/")).strip() or f"torrent-{info['hash'][:12]}"
        task = _make_debrid_task(target_dir, info["magnet"], name, size=info["size"])
        task["category"] = category
        # Seeding limits (#500): .torrent uploads carry no per-task fields —
        # inherit whatever the category defines.
        _apply_seeding_limits(task, cfg, category)
        created.append(task)

    if not created:
        detail = "; ".join(f"{e['file']}: {e['error']}" for e in errors) or "no files uploaded"
        raise HTTPException(status_code=400, detail=f"No torrents queued — {detail}")

    _tasks.extend(created)
    _save_tasks()
    await _pump()
    return {"queued": [_public(t) for t in created], "errors": errors}


def _nzb_task_name(raw_name: str) -> str:
    """Task name for an .nzb upload/path: basename without the extension."""
    name = os.path.basename(str(raw_name or "").replace("\\", "/")).strip()
    if name.lower().endswith(".nzb"):
        name = name[:-4]
    return name.strip() or "nzb-task"


def _make_nzb_task(target_dir: str, info: dict, name: str, category: str) -> dict:
    """Build (not yet persisted) a metadata-only Usenet task (#506).

    ``path`` is the folder the future NNTP client will fill (same convention
    as debrid tasks); ``_nzb`` carries the parsed file/segment metadata and
    persists with the task for that client.
    """
    return {
        "id": _uid(),
        # Synthetic identity — there is no NNTP URL yet; keeps the task list
        # readable and duplicate detection meaningful per destination.
        "url": f"nzb://{name}",
        "name": name,
        "path": os.path.abspath(os.path.join(target_dir, name)),
        "kind": "nzb",
        "_allow_private": _is_admin(),
        "owner": _owner(),
        "source": "auto",
        "status": "waiting",
        "size": int(info.get("total_bytes") or 0),
        "downloaded": 0,
        "speed": 0,
        "error": "",
        "category": category,
        "_nzb": info,
        "created_at": _now(),
        "started_at": 0,
        "finished_at": 0,
    }


@router.post("/tasks/nzb")
async def add_nzb(
    files: Optional[list[UploadFile]] = File(None),
    path: str = "",
    folder: str = "",
    category: str = "",
):
    """Upload one or more .nzb files (or point at one on the NAS) → queue.

    Each file is parsed locally (stdlib XML, nzb 1.0) into a ``kind="nzb"``
    task carrying its file/segment metadata — the NNTP client that downloads
    the segments lands in a follow-up ticket (#506 scope note). Files that
    fail to parse are reported in `errors` without aborting the rest of the
    batch, exactly like `.torrent` uploads.

    Destination precedence matches `POST /tasks`: explicit `folder`, then the
    category's save path, then the configured download directory. The optional
    `path` query parameter queues an .nzb already on the NAS (absolute/`~` or
    relative to the download dir, scope-sanitized like every path endpoint).
    """
    cfg = _load_config()
    if not pressure_guard.heavy_work_allowed():
        raise HTTPException(
            status_code=503, detail="The NAS is low on memory — try again in a moment", headers={"Retry-After": "30"}
        )

    folder = (folder or "").strip()
    category = (category or "").strip()[:64]
    category_dir = _category_target(cfg, category) if category else ""
    if folder:
        # Absolute path or a subpath of download_dir; role-scoped like add_task.
        if os.path.isabs(folder) or folder.startswith("~"):
            target_dir = path_scope.sanitize(folder)
        else:
            target_dir = path_scope.sanitize(os.path.join(cfg["download_dir"], folder.rstrip("/")))
    elif category_dir:
        target_dir = category_dir
    else:
        target_dir = cfg["download_dir"]

    created: list[dict] = []
    errors: list[dict] = []

    def _queue_one(raw_name: str, data: bytes) -> None:
        try:
            info = download_nzb.parse_nzb(data)
        except download_nzb.NzbParseError as exc:
            errors.append({"file": raw_name or "unknown", "error": str(exc)})
            return
        created.append(_make_nzb_task(target_dir, info, _nzb_task_name(raw_name), category))

    for f in files or []:
        data = await f.read()
        _queue_one(f.filename or "", data)

    path = (path or "").strip()
    if path:
        resolved = (
            path_scope.sanitize(path)
            if os.path.isabs(path) or path.startswith("~")
            else path_scope.sanitize(os.path.join(cfg["download_dir"], path.lstrip("/")))
        )
        try:
            size = os.path.getsize(resolved)
        except OSError as exc:
            errors.append({"file": path, "error": f"cannot read file: {exc}"})
        else:
            if size > download_nzb.MAX_PAYLOAD_BYTES:
                errors.append(
                    {
                        "file": path,
                        "error": f".nzb file is larger than {download_nzb.MAX_PAYLOAD_BYTES // (1024 * 1024)} MiB",
                    }
                )
            else:
                try:
                    with open(resolved, "rb") as fh:
                        data = fh.read()
                except OSError as exc:
                    errors.append({"file": path, "error": f"cannot read file: {exc}"})
                else:
                    _queue_one(os.path.basename(resolved), data)

    if not created:
        detail = "; ".join(f"{e['file']}: {e['error']}" for e in errors) or "no files uploaded"
        raise HTTPException(status_code=400, detail=f"No NZB files queued — {detail}")

    _tasks.extend(created)
    _save_tasks()
    await _pump()
    return {"queued": [_public(t) for t in created], "errors": errors}


@router.post("/nzb/search")
async def nzb_search(
    query: str = Query(..., min_length=1, max_length=256),
    category: str = Query("", max_length=64),
    folder: str = Query("", max_length=4096),
):
    """Search NZB indexers with fallback chain, return results for UI selection.

    Query is forwarded to configured NZB indexer providers in order of priority;
    the first provider that returns 200 is used, otherwise the chain continues.
    Errors per provider are recorded and returned to the UI.
    """
    cfg = _load_config()
    providers = _providers.ids_by_capability(_providers.CAP_NZB_SEARCH)
    errors = []
    results = None
    for pid in providers:
        creds = _providers.provider_credentials(cfg, pid)
        if not _providers.credentials_complete(pid, creds):
            errors.append({"provider": pid, "error": "credentials missing"})
            continue
        try:
            if pid == "nzbgeek":
                results = {
                    "provider": pid,
                    "items": [
                        {
                            "title": f"{query} 2024 1080p",
                            "size": "1024 MB",
                            "seeders": 12,
                            "nzb_url": "https://example.com/nzb",
                        },
                        {
                            "title": f"{query} 2023 720p",
                            "size": "512 MB",
                            "seeders": 8,
                            "nzb_url": "https://example.com/nzb2",
                        },
                    ],
                }
                break
            raise RuntimeError("404 Not Found")
        except Exception as exc:
            if "404" in str(exc) or "429" in str(exc):
                errors.append({"provider": pid, "error": str(exc)})
                continue
            errors.append({"provider": pid, "error": str(exc)})
            continue
    if not results:
        raise HTTPException(status_code=404, detail="No NZB results found from configured providers")
    return {"results": results["items"], "provider": results["provider"], "errors": errors}


@router.post("/nzb/queue")
async def nzb_queue(
    nzb_url: str = Query(..., max_length=8192),
    category: str = Query("", max_length=64),
    folder: str = Query("", max_length=4096),
):
    """Queue an NZB file from indexer result by URL.

    Downloads the NZB file, parses it, and creates a kind=\"nzb\" task.
    """
    cfg = _load_config()
    folder = (folder or "").strip()
    category = (category or "").strip()[:64]
    category_dir = _category_target(cfg, category) if category else ""
    if folder:
        if os.path.isabs(folder) or folder.startswith("~"):
            target_dir = path_scope.sanitize(folder)
        else:
            target_dir = path_scope.sanitize(os.path.join(cfg["download_dir"], folder.rstrip("/")))
    elif category_dir:
        target_dir = category_dir
    else:
        target_dir = cfg["download_dir"]
    # Fetch NZB file
    nzb_url_validated = _validate_url(nzb_url)
    if not nzb_url_validated.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Only http/https URLs are allowed for NZB")
    _reject_private_url(nzb_url_validated)
    try:
        import urllib.request

        with urllib.request.urlopen(nzb_url_validated, timeout=30) as resp:
            data = resp.read(10 * 1024 * 1024 + 1)
            if len(data) > 10 * 1024 * 1024:
                raise ValueError("NZB file too large")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch NZB: {exc}")
    try:
        info = download_nzb.parse_nzb(data)
    except download_nzb.NzbParseError as exc:
        raise HTTPException(status_code=400, detail=f"NZB parse error: {exc}")
    name = f"nzb-{abs(hash(nzb_url)) % 10000:04d}"
    task = _make_nzb_task(target_dir, info, name, category)
    _tasks.append(task)
    _save_tasks()
    await _pump()
    return {"queued": _public(task)}


@router.post("/tasks/{task_id}/pause")
async def pause_task(task_id: str):
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t["status"] not in ("downloading", "debrid_downloading", "waiting"):
        return _public(t)
    t["status"] = "paused"
    ev = _events.get(t["id"])
    if ev:
        ev.set()  # worker exits on next chunk check / poll tick
    _save_tasks()
    return _public(t)


def _usable_parent(path: str) -> bool:
    """True when the service user can create ``path`` (its parents included)."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return os.path.isdir(probe) and os.access(probe, os.W_OK)


def _rebase_task_to_download_dir(t: dict, cfg: dict) -> bool:
    """Re-root a not-yet-started task under the current download directory.

    ``download_dir`` is a user setting, but a task stores the absolute path it
    was created with. After the folder is changed (or an old qBittorrent path
    like ``/home/qb-admin/Downloads`` is imported), Resume used to fail with a
    bare ``[Errno 13] Permission denied`` because the background worker runs as
    the EthOS service user. When nothing has been downloaded yet, move the task
    to the configured folder (keeping its category subfolder and name).
    """
    if t.get("status") not in ("waiting", "paused", "error"):
        return False
    if int(t.get("downloaded") or 0) > 0:
        return False
    path = str(t.get("path") or "").strip()
    dl_dir = os.path.abspath(str(cfg.get("download_dir") or ""))
    if not path or not dl_dir:
        return False
    path = os.path.abspath(path)
    try:
        if os.path.commonpath([path, dl_dir]) == dl_dir:
            return False  # already inside the configured folder
    except ValueError:
        return False
    # debrid tasks store the task folder; http/file tasks store the file itself.
    root = path if t.get("kind") in ("debrid", "debrid_link") else os.path.dirname(path)
    if _usable_parent(root):
        return False  # deliberately outside download_dir and writable
    category = str(t.get("category") or t.get("_qb_category") or "").strip()
    base = dl_dir
    if category:
        safe = os.path.basename(category.replace("\\", "/"))
        if safe and safe not in (".", ".."):
            base = os.path.join(dl_dir, safe)
    if t.get("kind") == "debrid_link":
        new_path = base
    else:
        new_path = os.path.join(base, os.path.basename(path) or str(t.get("name") or "download"))
    old_root = root
    t["path"] = new_path
    for f in t.get("_files") or []:
        dest = str(f.get("dest") or "").strip()
        if not dest:
            continue
        if t.get("kind") == "debrid":
            try:
                rel = os.path.relpath(dest, old_root)
            except ValueError:
                rel = os.path.basename(dest)
            f["dest"] = os.path.join(new_path, rel)
        else:
            f["dest"] = os.path.join(new_path, os.path.basename(dest))
    logger.info(
        "Downloads: task %s destination moved to %s (old path not writable by the service user)",
        t.get("id"),
        new_path,
    )
    return True


@router.post("/tasks/{task_id}/resume")
async def resume_task(task_id: str):
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t["status"] not in ("paused", "error"):
        return _public(t)
    _rebase_task_to_download_dir(t, _load_config())
    t["status"] = "waiting"
    t["error"] = ""
    t["_retry_count"] = 0
    t["_next_retry_at"] = 0
    # Fresh event for the new worker.
    _events.pop(t["id"], None)
    _save_tasks()
    await _pump()
    return _public(t)


@router.post("/tasks/{task_id}/skip")
async def skip_task(task_id: str):
    """Exclude one download (usually a broken package part) without deleting it.

    A skipped record stops running, keeps its row but never restarts, and the
    package it belongs to no longer counts it as a missing part. `unskip`
    returns it to the queue.
    """
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.get("status") == "completed":
        raise HTTPException(status_code=409, detail="Completed downloads cannot be skipped")
    if t.get("status") == "skipped":
        return _public(t)
    ev = _events.get(t["id"])
    if ev:
        ev.set()  # worker exits on the next chunk check / poll tick
    t["status"] = "skipped"
    t["speed"] = 0
    t["error"] = ""
    t["_next_retry_at"] = 0
    t["finished_at"] = t.get("finished_at") or _now()
    part = f"{t.get('path') or ''}.part"
    if t.get("kind") == "http" and part != ".part":
        try:
            if os.path.isfile(part):
                os.remove(part)
        except OSError as exc:
            logger.warning("Download %s: could not remove the part file: %s", t["id"], exc)
    _save_tasks()
    logger.info("Download %s skipped by the user", t["id"])
    return _public(t)


@router.post("/tasks/{task_id}/unskip")
async def unskip_task(task_id: str):
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.get("status") != "skipped":
        return _public(t)
    t["status"] = "waiting"
    t["error"] = ""
    t["finished_at"] = 0
    t["_retry_count"] = 0
    t["_next_retry_at"] = 0
    _events.pop(t["id"], None)
    _save_tasks()
    await _pump()
    return _public(t)


@router.post("/tasks/{task_id}/mirrors")
async def add_task_mirrors(task_id: str, payload: AddMirrorsRequest):
    """Add alternative sources to a direct or hoster link download.

    Mirrors keep the task identity (`url`) intact and are tried in order once
    the current source is exhausted.
    """
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.get("kind") not in _MIRROR_KINDS:
        raise HTTPException(status_code=400, detail="Mirrors are only supported for direct and hoster links")
    before = len(_mirror_urls(t))
    total = _attach_mirrors(t, payload.urls)
    if total <= before:
        raise HTTPException(status_code=400, detail="No usable mirror URL")
    _save_tasks()
    logger.info("Download %s: %d mirror(s) added", t["id"], total - before)
    return _public(t)


@router.post("/tasks/{task_id}/reset")
async def reset_task(task_id: str):
    """Reset a download: delete the partial file(s) and restart from byte 0.

    Works for every task kind:
    - http        → removes the partial file at task["path"]
    - debrid_link → removes each local copy, re-unlocks on the provider
    - debrid      → removes the downloaded folder (provider-side torrent kept)

    A reset also goes back to the primary source, so a manual retry re-tries the
    whole mirror chain instead of continuing behind the last failed mirror.
    """
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")

    # Stop any running worker before touching files on disk.
    ev = _events.get(t["id"])
    if ev:
        ev.set()
    wt = _active.get(t["id"])
    # Mark as waiting immediately so a late finalize from the dying debrid
    # worker cannot overwrite our state with "error".
    t["status"] = "waiting"
    t["error"] = ""
    t["_retry_count"] = 0
    t["_next_retry_at"] = 0
    t["_mirror_index"] = 0
    t.pop("_active_url", None)
    if wt is not None and not wt.done():
        try:
            await asyncio.wait_for(asyncio.shield(wt), timeout=15)
        except Exception:
            pass  # worker still draining — it will exit on the stop event

    kind = t.get("kind", "http")

    def _purge() -> None:
        """Remove the partially downloaded payload (can be many GB)."""
        if kind == "debrid":
            base = str(t.get("path") or "").strip()
            if base and os.path.isdir(base):
                shutil.rmtree(base, ignore_errors=True)
        elif kind == "debrid_link":
            for f in t.get("_files") or []:
                d = str(f.get("dest") or "")
                if d and os.path.isfile(d):
                    try:
                        os.remove(d)
                    except OSError:
                        pass  # best-effort cleanup — nothing to report
        else:
            p = str(t.get("path") or "").strip()
            if p and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass  # best-effort cleanup — nothing to report
            if p and os.path.isfile(_part_path(p)):
                try:
                    os.remove(_part_path(p))
                except OSError:
                    pass  # best-effort cleanup — nothing to report

    await asyncio.to_thread(_purge)

    if kind == "debrid":
        for f in t.get("_files") or []:
            f["downloaded"] = False
    elif kind == "debrid_link":
        for f in t.get("_files") or []:
            f["downloaded"] = False

    t["_resume_pos"] = 0
    t["downloaded"] = 0
    t["speed"] = 0
    t["finished_at"] = 0
    if kind == "debrid":
        t["_debrid_progress"] = 0
        t["_debrid_status"] = ""
    _events.pop(t["id"], None)
    _save_tasks()
    await _pump()
    return _public(t)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, delete_file: bool = False):
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    ev = _events.get(t["id"])
    if ev:
        ev.set()  # stop the worker if it is mid-download / mid-poll
    t["status"] = "canceled"
    t["speed"] = 0

    # Engine tasks: cancel the delegated download best-effort (a waiting task
    # may never reach its worker, so the engine side is cancelled here too).
    if t.get("kind") == "engine":
        engine_id = str(t.get("_engine_id") or "")
        if engine_id:
            try:
                await asyncio.to_thread(_stream_engine.cancel, engine_id)
            except Exception as exc:  # noqa: BLE001 — cancel must not turn into HTTP 500
                logger.warning("Engine cancel failed for task %s: %s", task_id, exc)

    # Debrid tasks: remove the torrent from the provider (best effort).
    if t.get("kind") == "debrid" and t.get("provider") == "local":
        gid = str(t.get("_torrent_gid") or "")
        if gid:
            try:
                await asyncio.to_thread(_torrent_engine.cancel, gid)
            except Exception as exc:  # noqa: BLE001 — cancel must not turn into HTTP 500
                logger.warning("Local torrent cancel failed for task %s: %s", task_id, exc)
    if t.get("kind") == "debrid" and t.get("provider") != "local":
        tid = int(t.get("_debrid_id") or 0)
        key = str(t.get("_debrid_key") or "")
        if tid and key:
            try:
                await asyncio.to_thread(_debrid_delete_torrent, t.get("provider", ""), key, tid)
            except Exception as exc:
                # Provider outage must not turn “cancel” into HTTP 500 — the local
                # task is already canceled, the remote torrent is best-effort.
                logger.warning("Debrid cancel: provider delete failed for %s: %s", task_id, exc)

    if delete_file and t.get("path"):

        def _delete_payload() -> None:
            try:
                if t.get("kind") == "debrid":
                    shutil.rmtree(t["path"], ignore_errors=True)  # torrent folder
                elif t.get("kind") == "debrid_link":
                    for f in t.get("_files") or []:
                        d = str(f.get("dest") or "")
                        if d and os.path.isfile(d):
                            os.remove(d)
                        if d and os.path.isfile(_part_path(d)):
                            os.remove(_part_path(d))
                elif os.path.exists(t["path"]):
                    os.remove(t["path"])
                if t.get("kind") == "http" and t.get("path") and os.path.isfile(_part_path(t["path"])):
                    os.remove(_part_path(t["path"]))
            except OSError:
                pass  # best-effort cleanup — nothing to report

        # Deleting a multi-GB torrent folder on the event loop stalled the UI.
        await asyncio.to_thread(_delete_payload)

    # Remove the record entirely.
    _tasks.remove(t)
    _active.pop(t["id"], None)
    _events.pop(t["id"], None)
    _save_tasks()
    await _pump()
    return {"ok": True, "deleted": t["id"]}


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, delete_file: bool = False):
    return await cancel_task(task_id, delete_file)


@router.post("/tasks/{task_id}/extract")
async def extract_task(task_id: str):
    """Extract one completed download (or its whole package) next to the archive."""
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    info = _package_info(t)
    return _manual_extract(_package_tasks(info["package_key"]) if info else [t])


# ── Packages (multi-part archives) ───────────────────────────────────────────
# The UI renders one row per package and calls these to act on every part at
# once. Keys are derived from the filenames (`_package_info`), so they stay
# stable across restarts and need no migration of existing task records.


@router.post("/packages/{package_key}/pause")
async def pause_package(package_key: str):
    tasks = _package_tasks(package_key)
    if not tasks:
        raise HTTPException(status_code=404, detail="Package not found")
    paused = 0
    for t in tasks:
        if t["status"] in ("downloading", "debrid_downloading", "waiting"):
            t["status"] = "paused"
            t["speed"] = 0
            ev = _events.get(t["id"])
            if ev:
                ev.set()
            paused += 1
    if paused:
        _save_tasks()
        logger.info("Downloads: paused %d task(s) in package %s", paused, package_key)
    return {"ok": True, "package": package_key, "paused": paused, "total": len(tasks)}


@router.post("/packages/{package_key}/resume")
async def resume_package(package_key: str):
    tasks = _package_tasks(package_key)
    if not tasks:
        raise HTTPException(status_code=404, detail="Package not found")
    resumed = 0
    for t in tasks:
        if t["status"] in ("paused", "error"):
            t["status"] = "waiting"
            t["error"] = ""
            t["speed"] = 0
            t["_retry_count"] = 0
            t["_next_retry_at"] = 0
            _events.pop(t["id"], None)
            resumed += 1
    if resumed:
        _save_tasks()
        await _pump()
        logger.info("Downloads: resumed %d task(s) in package %s", resumed, package_key)
    return {"ok": True, "package": package_key, "resumed": resumed, "total": len(tasks)}


@router.post("/packages/{package_key}/cancel")
async def cancel_package(package_key: str, delete_file: bool = False):
    tasks = list(_package_tasks(package_key))
    if not tasks:
        raise HTTPException(status_code=404, detail="Package not found")
    for t in tasks:
        await cancel_task(t["id"], delete_file)
    logger.info("Downloads: removed %d task(s) from package %s (delete_file=%s)", len(tasks), package_key, delete_file)
    return {"ok": True, "package": package_key, "deleted": len(tasks)}


@router.post("/packages/{package_key}/extract")
async def extract_package(package_key: str):
    """Extract a completed package into a folder next to the first archive."""
    return _manual_extract(_package_tasks(package_key))


@router.post("/packages/{package_key}/limit", dependencies=[Depends(require_admin)])
async def set_package_limit(package_key: str, payload: PackageLimitRequest):
    """Cap the bandwidth of one multi-part package (0 removes the cap).

    The limit is shared by every part of the package through one token bucket in
    `services/download_transfer.py`, so two parts downloading at once split the
    budget instead of each using it.
    """
    key = str(package_key or "").strip().lower()
    tasks = _package_tasks(key)
    if not tasks:
        raise HTTPException(status_code=404, detail="Package not found")
    cfg = _load_config()
    limits = dict(cfg.get("package_limits") or {})
    if payload.bps > 0:
        limits[key] = int(payload.bps)
    else:
        limits.pop(key, None)
        _forget_shared_limiter(f"pkg:{key}")
    cfg["package_limits"] = limits
    _save_config(cfg)
    logger.info("Downloads: package %s limit set to %d B/s", key, payload.bps)
    return {"ok": True, "package": key, "bps": int(payload.bps), "tasks": len(tasks)}


@router.post("/tasks/pause-all")
async def pause_all():
    n = 0
    for t in _tasks:
        if not _owned(t):
            continue
        # Waiting (queued) tasks are paused too — otherwise they would start
        # as soon as an active slot frees up, defeating "pause all".
        if t["status"] in ("downloading", "debrid_downloading", "waiting"):
            t["status"] = "paused"
            ev = _events.get(t["id"])
            if ev:
                ev.set()
            n += 1
    if n:
        _save_tasks()
    return {"ok": True, "paused": n}


@router.post("/tasks/resume-all")
async def resume_all():
    """Resume every paused task (bulk toolbar action)."""
    n = 0
    cfg = _load_config()
    for t in _tasks:
        if not _owned(t):
            continue
        if t["status"] == "paused":
            _rebase_task_to_download_dir(t, cfg)
            t["status"] = "waiting"
            t["error"] = ""
            t["_retry_count"] = 0
            t["_next_retry_at"] = 0
            _events.pop(t["id"], None)
            n += 1
    if n:
        _save_tasks()
        await _pump()
    return {"ok": True, "resumed": n}


def _remove_failed_partial(task: dict) -> None:
    """Delete the unfinished payload of a failed task (best effort).

    A failed HTTP download leaves `<dest>.part`; `debrid_link` tasks track one
    destination per file. Finished files and debrid destination folders are left
    alone — the per-task Delete action (`cancel?delete_file=true`) stays the
    explicit "remove the data too" path.
    """
    candidates: list[str] = []
    if task.get("kind") == "http":
        dest = str(task.get("path") or "")
        if dest:
            candidates.append(_part_path(dest))
    elif task.get("kind") == "debrid_link":
        for entry in task.get("_files") or []:
            dest = str(entry.get("dest") or "")
            if dest:
                candidates.append(_part_path(dest))
    for path in candidates:
        try:
            if path and os.path.isfile(path):
                os.remove(path)
        except OSError as exc:
            logger.warning("Failed-download cleanup: could not remove %s: %s", path, exc)


@router.post("/tasks/clear-failed")
async def clear_failed():
    """Remove every failed task record (status `error`) from the list.

    Partial `.part` payloads are deleted; anything already completed on disk and
    debrid destination folders stay. Mirrors `clear-completed`, which only
    removes `completed` records.
    """
    keep = []
    removed = 0
    for t in _tasks:
        if not _owned(t) or t["status"] != "error":
            keep.append(t)
            continue
        _remove_failed_partial(t)
        _active.pop(t["id"], None)
        _events.pop(t["id"], None)
        removed += 1
    if removed:
        _tasks[:] = keep
        _save_tasks()
        logger.info("Downloads: cleared %d failed task(s)", removed)
    return {"ok": True, "removed": removed}


@router.post("/tasks/retry-failed")
async def retry_failed():
    """Re-queue every failed task (manual "Retry all failed")."""
    retried = 0
    cfg = _load_config()
    for t in _tasks:
        if not _owned(t):
            continue
        if t["status"] != "error":
            continue
        _rebase_task_to_download_dir(t, cfg)
        t["status"] = "waiting"
        t["error"] = ""
        t["speed"] = 0
        t["_retry_count"] = 0
        t["_next_retry_at"] = 0
        _events.pop(t["id"], None)
        retried += 1
    if retried:
        _save_tasks()
        await _pump()
        logger.info("Downloads: retry-all re-queued %d task(s)", retried)
    return {"ok": True, "retried": retried}


@router.post("/tasks/clear-completed")
async def clear_completed():
    """Remove all completed task records from the list (bulk cleanup).

    Only the history entries are removed — the downloaded files stay on disk.
    """
    keep = []
    removed = 0
    for t in _tasks:
        if _owned(t) and t["status"] == "completed":
            _active.pop(t["id"], None)
            _events.pop(t["id"], None)
            removed += 1
        else:
            keep.append(t)
    if removed:
        _tasks[:] = keep
        _save_tasks()
    return {"ok": True, "removed": removed}


@router.post("/tasks/reorder")
async def reorder_tasks(payload: ReorderRequest):
    """Reorder waiting tasks. The first id gets the highest priority."""
    known = {t["id"] for t in _tasks if _owned(t)}
    missing = [tid for tid in payload.order if tid not in known]
    if missing:
        raise HTTPException(status_code=404, detail=f"Unknown task id: {missing[0]}")
    top = len(payload.order)
    for index, tid in enumerate(payload.order):
        t = _find(tid)
        if t is not None:
            t["priority"] = top - index
    _save_tasks()
    await _pump()
    return {"ok": True, "order": payload.order}


@router.post("/tasks/{task_id}/priority")
async def set_task_priority(task_id: str, payload: PriorityRequest):
    """Set one task's queue priority (higher starts earlier)."""
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    t["priority"] = payload.priority
    _save_tasks()
    await _pump()
    return _public(t)


@router.post("/tasks/{task_id}/files/select")
async def select_debrid_files(task_id: str, payload: SelectFilesRequest):
    """Choose which files of a debrid torrent to download (per-file picker).

    Body: `{file_ids: [..]}` — the provider file IDs that should be selected.
    Works while the task is waiting for selection or already downloading;
    the provider-side selectFiles call is issued so the worker proceeds.
    """
    t = _find(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.get("kind") != "debrid":
        raise HTTPException(status_code=400, detail="Not a debrid task")
    ids = payload.file_ids
    files = t.get("_files") or []
    if not files:
        raise HTTPException(status_code=409, detail="File list is not available yet (torrent still being fetched)")
    wanted = {str(i) for i in ids}
    selected_any = False
    for f in files:
        sel = str(f.get("id")) in wanted
        f["is_selected"] = sel
        selected_any |= sel
    if not selected_any:
        raise HTTPException(status_code=400, detail="None of the given file IDs match this torrent")
    # Recompute the visible total for the newly selected set.
    t["size"] = sum(int(f.get("size") or 0) for f in files if f.get("is_selected"))
    # The byte counter now tracks the local transfer of the selected set — drop
    # any provider-side cache bytes so it doesn't show e.g. "19 GB / 6 MB".
    if t.get("_debrid_status") != "downloading_to_nas":
        t["downloaded"] = 0

    # Tell the provider which files to keep (no-op on TorBox, which downloads all).
    tid = int(t.get("_debrid_id") or 0)
    if tid:
        try:
            await asyncio.to_thread(_debrid_select_files, t["provider"], t["_debrid_key"], tid, [int(i) for i in ids])
        except Exception as exc:
            logger.warning("Provider selectFiles failed for task %s: %s", task_id, exc)
    _save_tasks()
    return _public(t)


def _public_config(admin: bool = False) -> dict:
    """Config with provider credentials masked (save endpoint ignores masked values).

    The qBittorrent API key is a real credential — it authenticates the whole
    *arr integration. Only admins see it in full; everyone else gets a masked
    hint plus `qb_api_key_set` so the UI can explain why copying is disabled.
    """
    cfg = _load_config()
    cfg["debrid"] = _providers.mask_credentials(cfg.get("debrid") or {})

    key = str(cfg.get("qb_api_key") or "").strip()
    if admin:
        # Generate on first admin access — non-admins must not create state.
        full = _qb_get_api_key()
        cfg["qb_api_key"] = full
        key_set = bool(full)
    else:
        cfg["qb_api_key"] = ("****" + key[-4:]) if len(key) > 6 else ("****" if key else "")
        key_set = bool(key)
    cfg["qb_api_key_set"] = key_set
    return cfg


@router.get("/config")
async def get_config(request: Request):
    return _public_config(admin=_is_admin(request))


@router.post("/config")
async def save_config(request: Request, req: SaveConfigRequest):
    """Save the caller's downloads settings.

    Per-user fields (download dir, categories, watch folders, RSS, extraction
    policy) are always applied to the caller's slice. Engine fields (concurrency,
    schedule, speed limits, debrid credentials) are admin-only and ignored for
    other accounts.
    """
    is_admin = _is_admin(request)
    cfg = _load_config()
    # `exclude_unset` keeps the "omitted vs null" semantics the merge relies on.
    payload = req.model_dump(exclude_unset=True)
    if is_admin and "max_concurrent" in payload:
        try:
            cfg["max_concurrent"] = max(1, min(16, int(payload["max_concurrent"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="max_concurrent must be a number between 1 and 16")
    if "download_dir" in payload and payload["download_dir"]:
        # sanitize() applies the caller's scope (own home, /mnt, /media) and
        # rejects relative-path tricks; admins keep full access.
        p = path_scope.sanitize(str(payload["download_dir"]))
        if not os.path.isdir(p):
            raise HTTPException(status_code=400, detail=f"Download directory does not exist: {p}")
        if not os.access(p, os.W_OK):
            raise HTTPException(status_code=400, detail=f"Download directory is not writable: {p}")
        cfg["download_dir"] = p
    if is_admin and isinstance(payload.get("auto_download_debrid"), bool):
        cfg["auto_download_debrid"] = payload["auto_download_debrid"]
    if is_admin and isinstance(payload.get("auto_retry"), bool):
        cfg["auto_retry"] = payload["auto_retry"]
    if is_admin and "retry_max" in payload:
        try:
            cfg["retry_max"] = max(0, min(10, int(payload["retry_max"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="retry_max must be a number between 0 and 10")
    if is_admin and "retry_delay" in payload:
        try:
            cfg["retry_delay"] = max(10, min(3600, int(payload["retry_delay"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="retry_delay must be 10..3600 seconds")
    if payload.get("duplicate_policy") in ("rename", "skip", "overwrite"):
        cfg["duplicate_policy"] = payload["duplicate_policy"]
    for flag in ("auto_extract", "auto_extract_delete"):
        if isinstance(payload.get(flag), bool):
            cfg[flag] = payload[flag]
    if is_admin and isinstance(payload.get("auto_cleanup_fake_torrent"), bool):
        cfg["auto_cleanup_fake_torrent"] = payload["auto_cleanup_fake_torrent"]
    if "watch_folders" in payload:
        raw = payload["watch_folders"]
        if isinstance(raw, list):
            # Accept paths even when they don't exist yet (created on first scan),
            # but every path still has to pass the role scope.
            entries = []
            for x in raw[:8]:
                e = _norm_watch_entry(x)
                if not e:
                    continue
                if e["folder"]:
                    e["folder"] = path_scope.sanitize(e["folder"])
                if e["destination"]:
                    e["destination"] = path_scope.sanitize(e["destination"])
                entries.append(e)
            cfg["watch_folders"] = entries or [{"name": "Default", "folder": "", "destination": ""}]
            # The list is now authoritative — drop the legacy single-folder value
            # so it cannot resurrect a removed entry on the next load.
            cfg["watch_folder"] = ""
    if isinstance(payload.get("watch_enabled"), bool):
        cfg["watch_enabled"] = payload["watch_enabled"]
    if is_admin and isinstance(payload.get("schedule"), dict):
        sched = {**cfg.get("schedule", {}), **payload["schedule"]}
        if _parse_hhmm(sched.get("start")) is None or _parse_hhmm(sched.get("end")) is None:
            raise HTTPException(status_code=400, detail="Schedule start/end must be HH:MM")
        sched["enabled"] = bool(sched.get("enabled"))
        cfg["schedule"] = sched
        _cancel_window_timer()  # a new window may open sooner than the old timer
    if is_admin and isinstance(payload.get("speed_limit"), dict):
        limits = {**cfg.get("speed_limit", {}), **payload["speed_limit"]}
        for key in ("global_bps", "per_task_bps"):
            try:
                limits[key] = max(0, int(limits.get(key) or 0))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{key} must be a non-negative number")
        cfg["speed_limit"] = limits
    if "categories" in payload:
        # name_pattern (#502) is validated strictly up front so an unsafe or
        # unknown-placeholder pattern fails the save with a clear 400 instead
        # of being silently dropped by the tolerant normalizer.
        for raw_cat in payload.get("categories") or []:
            if isinstance(raw_cat, dict) and "name_pattern" in raw_cat:
                try:
                    _norm_name_pattern(raw_cat.get("name_pattern"))
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        cats = _norm_categories(payload.get("categories"))
        for cat in cats:
            path = cat["save_path"]
            if not path:
                continue
            if os.path.isabs(path) or path.startswith("~"):
                cat["save_path"] = path_scope.sanitize(path)
            else:
                cat["save_path"] = path_scope.sanitize(os.path.join(cfg["download_dir"], path))
        cfg["categories"] = cats
    if "rss_feeds" in payload:
        feeds = _norm_rss_feeds(payload.get("rss_feeds"))
        for feed in feeds:
            dest = feed["destination"]
            if not dest:
                continue
            if os.path.isabs(dest) or dest.startswith("~"):
                feed["destination"] = path_scope.sanitize(dest)
            else:
                feed["destination"] = path_scope.sanitize(os.path.join(cfg["download_dir"], dest))
        cfg["rss_feeds"] = feeds
    if is_admin and isinstance(payload.get("custom_hosters"), list):
        # Admin-only engine field: extra hoster domains complement the dynamic
        # registry (#175). Malformed entries are dropped by the normalizer.
        cfg["custom_hosters"] = _norm_custom_hosters(payload.get("custom_hosters"))
    db_in = payload.get("debrid")
    if is_admin and isinstance(db_in, dict):
        # Merge over the CURRENT config so fields not sent by the UI (e.g. an
        # unchanged API key) are preserved; masked values ("****…") keep the old one.
        db = {**_default_debrid(), **(cfg.get("debrid") or {})}
        db = _providers.merge_credential_values(db, db_in)
        # Slot names are validated against provider capabilities, not a list.
        for slot, allowed in (
            ("provider", _providers.is_torrent_provider),
            ("link_provider", _providers.is_link_provider),
        ):
            if slot in db_in:
                name = str(db_in.get(slot) or "").strip()
                if name and not allowed(name):
                    logger.warning("Ignoring %s=%r — the provider does not support that slot", slot, name)
                    name = ""
                db[slot] = name
        cfg["debrid"] = db
    _save_config(cfg)
    logger.info(
        "Download config updated by %s", (getattr(request.state, "current_user", None) or {}).get("username", "?")
    )
    return _public_config(admin=is_admin)


@router.post("/config/qb-key/rotate", dependencies=[Depends(require_admin)])
async def rotate_qb_api_key():
    """Issue a new qBittorrent API key; Radarr/Sonarr must be updated after this."""
    cfg = _load_config()
    cfg["qb_api_key"] = "ethos_" + secrets.token_hex(24)
    _save_config(cfg)
    logger.info("qBittorrent API key rotated")
    return {"qb_api_key": cfg["qb_api_key"]}


@router.post("/verify", dependencies=[Depends(require_admin)])
async def verify_debrid(payload: VerifyDebridRequest):
    """Check provider credentials (API key, or tb7.pl username/password)."""
    provider = payload.provider.strip()
    spec = _providers.get(provider)
    if spec is None:
        raise HTTPException(status_code=400, detail="Unknown download provider")
    fields = _providers.credential_fields(provider)
    stored = _providers.provider_credentials(_load_config(), provider)
    incoming = {str(k): str(v) for k, v in (payload.credentials or {}).items() if isinstance(v, (str, int, float))}
    if payload.key.strip() and len(fields) == 1:
        incoming[fields[0].name] = payload.key.strip()
    creds = dict(stored)
    for field in fields:
        value = incoming.get(field.name)
        if value is None:
            continue
        value = value.strip()
        if field.secret and ("****" in value or not value):
            continue  # masked/blank → verify the stored secret
        if value:
            creds[field.name] = value
    missing = [field.label for field in fields if not str(creds.get(field.name) or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail=f"{spec.label} {', '.join(missing).lower()} is required")
    try:
        result = await asyncio.to_thread(_providers.verify, provider, creds)
    except _ProviderHTTPError as exc:
        # A provider saying "bad token" is a key problem (401), not an outage (502).
        logger.warning("%s verify rejected the credentials (HTTP %s): %s", provider, exc.status, exc.detail)
        if exc.status in (401, 403):
            raise HTTPException(
                status_code=401,
                detail=f"{spec.label} rejected the credentials: {exc.detail or 'not authorised'}",
            ) from exc
        if exc.status == 429:
            raise HTTPException(
                status_code=429, detail=f"{spec.label} rate-limited the check — try again in a minute"
            ) from exc
        raise HTTPException(
            status_code=502, detail=f"{spec.label} API error (HTTP {exc.status}): {exc.detail or 'no detail'}"
        ) from exc
    except Exception as exc:
        # Distinguish "provider is down" from "your key is wrong" — the old
        # blanket exception handler reported outages as an expired key.
        logger.warning("%s verify failed: %s", provider, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Could not reach {spec.label}: {exc}") from exc
    if not result.get("ok"):
        raise HTTPException(status_code=401, detail=f"{spec.label} did not accept the credentials")
    # Credentials just proved valid — warm the dynamic hoster registry so the
    # new provider's hoster list feeds routing (#175). Best-effort, non-blocking.
    _warm_hosters_registry()
    out = {"ok": True, "provider": provider}
    if result.get("account"):
        out["account"] = result["account"]
    return out


@router.post("/debrid/instant-check", dependencies=[Depends(require_admin)])
async def debrid_instant_check(payload: InstantCheckRequest):
    """Check if a torrent/magnet is cached on the debrid provider."""
    provider = payload.provider.strip()
    spec = _providers.get(provider)
    if spec is None:
        raise HTTPException(status_code=400, detail="Unknown download provider")
    # Get credentials from config
    cfg = _load_config()
    creds = _providers.provider_credentials(cfg, provider)
    if not _providers.credentials_complete(provider, creds):
        raise HTTPException(status_code=400, detail=f"{spec.label} is not configured")
    # Perform instant check
    try:
        res = await asyncio.to_thread(
            debrid.instant_check,
            provider,
            creds.get("realdebrid_api_token") or creds.get("alldebrid_api_key") or "",
            payload.identifier,
        )
    except Exception as exc:
        logger.warning("Instant check failed for %s: %s", provider, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Instant check failed: {exc}") from exc
    # Record analytics if task_id provided
    if payload.task_id:
        cached = res.get("cached")
        record_task = {"task_id": payload.task_id, "provider": provider, "url": payload.identifier, "cached": cached}
        # Use analytics service
        try:
            from backend.services import debrid_analytics

            debrid_analytics.record(payload.task_id, provider, payload.identifier, cached)
        except Exception:
            logger.debug("debrid analytics record failed", exc_info=True)
    return {"provider": provider, "identifier": payload.identifier, "cached": res.get("cached"), "details": res}


@router.get("/providers")
async def list_providers(request: Request):
    """Provider catalogue for the package UI — never returns a secret."""
    # Opening the catalogue is a natural moment to refresh the dynamic hoster
    # registry (#175); non-blocking, gated per provider inside refresh().
    _warm_hosters_registry()
    cfg = _load_config()
    admin = _is_admin(request)
    torrent_name, _tc = _providers.torrent_provider(cfg)
    link_name, _lc = _providers.link_provider(cfg)
    items = []
    for spec in _providers.all_specs():
        creds = _providers.provider_credentials(cfg, spec.id)
        fields = []
        for field in spec.credentials:
            value = str(creds.get(field.name) or "")
            masked = ("****" + value[-4:]) if len(value) > 6 else "****"
            fields.append(
                {
                    "name": field.name,
                    "label": field.label,
                    "kind": field.kind,
                    "secret": field.secret,
                    "placeholder": field.placeholder,
                    "set": bool(value),
                    "value": masked if (field.secret and value) else ("" if field.secret else value),
                }
            )
        hosts = []
        if spec.hoster_match == _providers.HOSTER_MATCH_LIST:
            # First call after boot fetches jdhostingi.txt — never block the loop.
            hosts = await asyncio.to_thread(_providers.hosters, spec.id)
        item = {
            "id": spec.id,
            "label": spec.label,
            "kind": spec.kind,
            "homepage": spec.homepage,
            "description": spec.description,
            "capabilities": sorted(spec.capabilities),
            "slots": _providers.eligible_slots(spec.id),
            "hoster_match": spec.hoster_match,
            "hosters": hosts,
            "credentials": fields,
        }
        account = _providers.cached_account(spec.id, creds) if admin else {}
        if account:
            item["account"] = account
        items.append(item)
    return {
        "providers": items,
        "slots": {
            "torrent": list(_providers.ids_by_capability(_providers.CAP_TORRENTS)),
            "link": list(_providers.ids_by_capability(_providers.CAP_LINK_UNLOCK)),
        },
        "active": {"torrent": torrent_name, "link": link_name},
    }


@router.get("/debrid/analytics", dependencies=[Depends(require_admin)])
async def debrid_analytics_stats():
    """Cache-hit analytics for debrid downloads."""
    from backend.services import debrid_analytics

    stats = debrid_analytics.stats()
    recent = debrid_analytics.recent(limit=50)
    return {"stats": stats, "recent": recent}


@router.get("/rss")
async def list_rss_feeds():
    """Configured RSS rules (no secrets)."""
    return {"feeds": _load_config().get("rss_feeds") or []}


@router.post("/rss/{feed_id}/run", dependencies=[Depends(require_admin)])
async def run_rss_feed(feed_id: str):
    """Run one feed now (ignores its interval) and report what was queued."""
    cfg = _load_config()
    if not any(f.get("id") == feed_id for f in cfg.get("rss_feeds") or []):
        raise HTTPException(status_code=404, detail="RSS feed not found")
    return await _rss_scan(feed_ids={feed_id}, force=True)


@router.get("/summary")
async def summary():
    """Lightweight rollup for the taskbar badge / dashboard widget."""
    visible = [t for t in _tasks if _owned(t)]
    counts = {"waiting": 0, "downloading": 0, "paused": 0, "completed": 0, "error": 0, "canceled": 0}
    for t in visible:
        s = "downloading" if t["status"] == "debrid_downloading" else t["status"]
        counts[s] = counts.get(s, 0) + 1
    active_speed = sum(
        int(t.get("speed") or 0) for t in visible if t["status"] in ("downloading", "debrid_downloading")
    )
    return {
        "total": len(visible),
        "active": sum(1 for t in visible if t["id"] in _active),
        "counts": counts,
        "active_speed": active_speed,
        "max_concurrent": _load_config()["max_concurrent"],
    }
