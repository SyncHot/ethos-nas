"""EthOS NAS — FastAPI Application Entry Point

Mounts all routers and serves the frontend SPA.
"""

import asyncio
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.config import APP_VERSION, DEFAULT_JWT_SECRET, settings
from backend.routers.system import router as system_router, stats_ws_router
from backend.routers.system_update import router as system_update_router
from backend.routers.system_os_update import router as system_os_update_router
from backend.routers.system_os_image import router as system_os_image_router
from backend.routers.processes import router as processes_router
from backend.routers.logs import router as logs_router
from backend.routers.logs_ws import (
    router as logs_ws_router,
    setup_broadcaster as _setup_log_broadcaster,
    teardown_broadcaster as _teardown_log_broadcaster,
)
from backend.routers.docker import router as docker_router
from backend.routers.docker_logs import router as docker_logs_router
from backend.routers.storage import router as storage_router
from backend.routers.network import router as network_router
from backend.routers.ddns import router as ddns_router
from backend.routers.files import router as files_router
from backend.routers.terminal import router as terminal_router
from backend.routers.auth import router as auth_router
from backend.routers.users import router as users_router
from backend.routers.groups import router as groups_router
from backend.routers.webauthn import router as webauthn_router
from backend.routers.setup import router as setup_router
from backend.routers.backup import router as backup_router
from backend.routers.endpoint_backup import router as endpoint_backup_router
from backend.services.backup_scheduler import (
    start_backup_scheduler,
    stop_backup_scheduler,
)
from backend.routers.shares import router as shares_router
from backend.routers.share_snapshots import router as share_snapshots_router
from backend.routers.snapshot_replication import router as snapshot_replication_router
from backend.routers.shares_recycle import router as shares_recycle_router
from backend.routers.nfs import router as nfs_router
from backend.routers.webdav import admin_router as webdav_admin_router
from backend.routers.webdav import dav_router as webdav_dav_router
from backend.routers.packages import router as packages_router
from backend.routers.gallery import router as gallery_router
from backend.routers.moments import router as moments_router
from backend.routers.downloads import (
    router as downloads_router,
    start_download_engine,
    start_watch_folder,
    stop_download_engine,
    stop_watch_folder,
)
from backend.routers.file_ops import router as file_ops_router
from backend.routers.files_extract import router as files_extract_router
from backend.routers.files_favorites import router as files_favorites_router
from backend.routers.files_media import router as files_media_router
from backend.routers.files_search import router as files_search_router
from backend.routers.files_content_search import router as files_content_search_router
from backend.routers.files_trash import router as files_trash_router
from backend.routers.files_versions import router as files_versions_router
from backend.routers.files_transcode import router as files_transcode_router
from backend.routers.files_upload import router as files_upload_router
from backend.routers.file_events_ws import _setup_event_broadcaster, router as file_events_router
from backend.routers.access_control import router as access_control_router
from backend.routers.smart import router as smart_router
from backend.routers.systemd import router as systemd_router
from backend.routers.cron import router as cron_router
from backend.routers.tasks import router as tasks_router
from backend.routers.music import router as music_router
from backend.routers.video_station import router as video_station_router
from backend.routers.ethos_service import router as ethos_service_router
from backend.routers.sync import router as sync_router
from backend.routers.sync_client import router as sync_client_router
from backend.routers.cloud_sync import router as cloud_sync_router
from backend.routers.updates import router as updates_router
from backend.routers.disk_clean import router as disk_clean_router
from backend.routers.notifications import router as notifications_router
from backend.routers.notifications_ws import (
    router as notifications_ws_router,
    setup_broadcaster as _setup_notification_broadcaster,
)
from backend.routers.health import router as health_router
from backend.routers.health_report import router as health_report_router
from backend.routers.surveillance import router as surveillance_router
from backend.routers.surveillance_ws import router as surveillance_ws_router
from backend.routers.share_links import router as share_links_router
from backend.routers.sharing import router as sharing_router
from backend.routers.s2s_vpn import router as s2s_vpn_router
from backend.routers.audit import router as audit_router
from backend.routers.power import router as power_router
from backend.routers.disk_power import router as disk_power_router
from backend.routers.security_advisor import router as security_advisor_router
from backend.routers.editor import router as editor_router
from backend.routers.editor_ssh import router as editor_ssh_router
from backend.routers.editor_ssh_terminal import router as editor_ssh_terminal_router
from backend.routers.appearance import router as appearance_router
from backend.routers.push import router as push_router
from backend.routers.certificates import router as certificates_router
from backend.routers.remote_access import router as remote_access_router
from backend.routers.metrics import router as metrics_router
from backend.routers.migration_assistant import router as migration_assistant_router
from backend.routers.sftp import router as sftp_router
from backend.routers.watch_rules import router as watch_rules_router
from backend.routers.snmp import router as snmp_router
from backend.routers.fim import router as fim_router
from backend.services.qb_compat import router as qb_compat_router, v2_router as qb_compat_v2_router
from backend.services.health_monitor_service import (
    start_health_monitor,
    stop_health_monitor,
)
from backend.services.net_stats_service import (
    start_net_stats_sampler,
    stop_net_stats_sampler,
)
from backend.services.retention_service import (
    start_retention_sweeper,
    stop_retention_sweeper,
)
from backend.services.autoban_service import (
    start_autoban,
    stop_autoban,
)

logging.basicConfig(
    level=(logging.DEBUG if settings.DEBUG else getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)),
    format="%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ethos-nas")

# API rate limiting (audit #555) — central limit for /api/* endpoints
API_RATE_LIMIT_PER_MINUTE = 100
API_RATE_WINDOW_SECONDS = 60
_API_RATE_ATTEMPTS: dict[str, list[float]] = {}
_API_RATE_LOCK = threading.Lock()


def _api_rate_cleanup(client_ip: str) -> None:
    now = time.monotonic()
    attempts = _API_RATE_ATTEMPTS.get(client_ip, [])
    fresh = [t for t in attempts if now - t < API_RATE_WINDOW_SECONDS]
    if fresh:
        _API_RATE_ATTEMPTS[client_ip] = fresh
    else:
        _API_RATE_ATTEMPTS.pop(client_ip, None)


def _api_rate_record(client_ip: str) -> None:
    now = time.monotonic()
    with _API_RATE_LOCK:
        _API_RATE_ATTEMPTS.setdefault(client_ip, []).append(now)


def _api_rate_limited(client_ip: str) -> bool:
    now = time.monotonic()
    with _API_RATE_LOCK:
        attempts = _API_RATE_ATTEMPTS.get(client_ip, [])
        fresh = [t for t in attempts if now - t < API_RATE_WINDOW_SECONDS]
        _API_RATE_ATTEMPTS[client_ip] = fresh
        return len(fresh) >= API_RATE_LIMIT_PER_MINUTE


# Diagnostics: one unified store (docs/logs.md) — in-process records, browser
# errors and native-package messages. The legacy app_events.jsonl is imported
# once and archived as logs/legacy-app-events.jsonl.
from backend.services.log_service import (  # noqa: E402
    init as _applog_init,
    attach_to_logging as _applog_attach,
)

_applog_init(
    settings.DATA_DIR / "logs",
    legacy_path=settings.DATA_DIR / "app_events.jsonl",
    ring_size=settings.LOG_RING_SIZE,
    max_bytes=settings.LOG_MAX_BYTES,
    file_count=settings.LOG_FILES,
    dedupe_window=settings.LOG_DEDUPE_WINDOW,
)
_applog_attach()

BASE_DIR = Path(__file__).parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


def _warn_insecure_config() -> None:
    """Refuse to start when no JWT secret could be established.

    `backend.config._bootstrap_jwt_secret()` generates and persists a random
    secret when none is configured, so this guard only fires when that failed
    (unwritable data dir) or when the operator explicitly opted into the
    placeholder with `ETHOS_ALLOW_INSECURE=1` (throwaway boxes only).

    A hard failure is the safe default here: running with the placeholder means
    every issued token is forgeable by anyone who reads the source.
    """
    if settings.DEBUG or settings.JWT_SECRET != DEFAULT_JWT_SECRET:
        return
    msg = (
        "SECURITY: ETHOS_JWT_SECRET is unset (built-in default) — every "
        "issued token would be forgeable. Generate one with "
        "`openssl rand -hex 32`, put it in /etc/ethos-nas/ethos.env as "
        "ETHOS_JWT_SECRET=…, then restart. Set ETHOS_ALLOW_INSECURE=1 only "
        "on a throwaway box."
    )
    logger.critical(msg)
    if settings.ALLOW_INSECURE:
        logger.warning("ETHOS_ALLOW_INSECURE=1 — continuing with the default JWT secret")
        try:
            from backend.services.notifications_service import emit_event

            emit_event("error", "Insecure JWT secret in use", msg, source="system")
        except Exception:
            logger.debug("Could not emit insecure-secret notification", exc_info=True)
        return
    raise RuntimeError(msg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle: startup → yield → shutdown.

    Registers the file mutation event broadcaster (service → WebSocket transport)
    so that every successful file operation is pushed to connected File Manager clients.
    """
    # Wire file mutation events → WebSocket transport for real-time sync
    _setup_event_broadcaster()

    # Wire Notification Center changes → /ws/notifications (badge + sheet push)
    _setup_notification_broadcaster()

    # Wire unified log entries → /ws/logs (live viewer + package attribution)
    _setup_log_broadcaster()

    # Run store migrations / report downgrades before anything reads a store
    try:
        from backend.services import json_store as _json_store

        _json_store.verify_versions()
    except Exception:
        logger.error("Store schema check failed", exc_info=True)

    # Per-user libraries: adopt the pre-multi-user stores into the admin's
    # directory and split the legacy music library (idempotent).
    try:
        from backend.services import user_data as _user_data

        _user_data.adopt_all()
    except Exception:
        logger.error("Per-user store migration failed", exc_info=True)

    # Move package state/directories to packages/apps/<id> (idempotent)
    try:
        from backend.services.packages_store import migrate_legacy as _migrate_packages

        _migrate_packages()
    except Exception:
        logger.error("Package store migration failed", exc_info=True)

    # Recycle bin: move the legacy flat trash into per-user namespaces (idempotent)
    try:
        from backend.services import trash_service as _trash_service

        _trash_migration = await asyncio.to_thread(_trash_service.migrate_legacy)
        if _trash_migration.get("moved") or _trash_migration.get("failed"):
            logger.info(
                "Trash migration: %d item(s) moved, %d failed",
                _trash_migration.get("moved", 0),
                _trash_migration.get("failed", 0),
            )
    except Exception:
        logger.error("Trash migration failed", exc_info=True)

    # Start the Downloads watch-folder scanner (no-op unless enabled in config)
    start_watch_folder()

    # Start the watch-rules scanner
    from backend.services import watch_rules as _watch_rules

    _watch_rules.start_watch_rules()

    # Start FIM scanner
    from backend.services import fim_service as _fim_service

    _fim_service.start_fim()

    # Run scheduled backups when their cron expression fires
    start_backup_scheduler()

    # Point-in-time snapshots of shared folders + schedule (ethos-os-release#59)
    from backend.services import share_snapshots as _share_snapshots

    _share_snapshots.start_scheduler()

    # Watch disk capacity + failed systemd units; emit Notification Center events
    start_health_monitor()

    # Low-power auto-shutdown policy checker (services/shutdown_policy_service.py, #181)
    from backend.services import shutdown_policy_service as _shutdown_policy

    _shutdown_policy.start_checker()

    # UPS self-test scheduler (#716)
    from backend.services import ups_self_test_service as _ups_self_test

    _ups_self_test.start_checker()

    # Power calendar checker (weekly WoL plans with exceptions, #717)
    from backend.services import power_schedule_service as _power_schedule

    _power_schedule.start_calendar_checker()

    # Record total RX/TX counters for the Network app's throughput history
    start_net_stats_sampler()

    # Per-device / per-share traffic accounting sampler
    from backend.services import traffic_accounting_service as _traffic_accounting

    _traffic_accounting.start_traffic_accounting_sampler()

    # Built-in DDNS updater (#146): keeps a DNS record on the current public IP.
    from backend.services import ddns_service as _ddns_service

    _ddns_service.start_checker()

    # Trim caches, the recycle bin and abandoned uploads (services/retention_service.py)
    start_retention_sweeper()

    # Resource metrics history sampler
    from backend.services.metrics_history_service import start_metrics_sampler as _start_metrics_sampler

    _start_metrics_sampler()

    # Audit trail retention (#147): drop events older than the policy window.
    try:
        from backend.services import audit_service as _audit_service

        await asyncio.to_thread(_audit_service.sweep)
    except Exception:
        logger.error("Audit retention sweep failed", exc_info=True)

    # Terminal clipboard images: delete pasted-* files older than the TTL
    # (routers/terminal.py keeps the registry; they land outside DATA_DIR).
    try:
        from backend.routers import terminal as _terminal_router

        await asyncio.to_thread(_terminal_router.sweep_pastes)
    except Exception:
        logger.error("Terminal paste sweep failed", exc_info=True)

    # Temporary, escalating IP bans from failed logins (services/autoban_service.py)
    start_autoban()

    # Core update check (signed release index) + apply helper result reconcile
    from backend.services.update_service import (
        reconcile_result as _reconcile_update_result,
        start_update_checker,
        stop_update_checker,
    )

    start_update_checker()
    try:
        _reconcile_update_result()
    except Exception:
        logger.error("Update result reconcile failed", exc_info=True)

    # OS package updates (apt) — background check + a previously unfinished
    # helper result. Sleeps first, so dev/test instances never touch apt.
    from backend.services.os_update_service import (
        reconcile_result as _reconcile_os_update_result,
        start_os_update_checker,
        stop_os_update_checker,
    )

    start_os_update_checker()
    try:
        _reconcile_os_update_result()
    except Exception:
        logger.error("OS update result reconcile failed", exc_info=True)

    # EthOS OS image (A/B) channel: signed index + standby-slot installs.
    from backend.services.os_image_service import (
        reconcile_result as _reconcile_os_image_result,
        start_os_image_checker,
        stop_os_image_checker,
    )

    start_os_image_checker()
    try:
        _reconcile_os_image_result()
    except Exception:
        logger.error("OS image result reconcile failed", exc_info=True)

    # Cameras: resume live/recording pipelines for enabled cameras
    from backend.services.camera_service import start_all_motion_threads, stop_all_motion_threads

    _motion_cams = start_all_motion_threads()
    if _motion_cams:
        logger.info("Cameras: %d pipeline(s) started", _motion_cams)

    # Resume queued downloads left over from a previous run (re-queued as `waiting` on load)
    await start_download_engine()

    # Start installed `runtime: venv` package services (no-op when none exist)
    from backend.services import package_runtime as _package_runtime
    from backend.services.task_registry import spawn as _spawn_task

    _spawn_task(_package_runtime.autostart_all(), name="package-autostart")

    # Tell the operator when an installed package has an update without making
    # them open Package Center first (services/package_update_service.py).
    from backend.services.package_update_service import (
        start_update_checker as _start_package_updates,
        stop_update_checker as _stop_package_updates,
    )

    _start_package_updates()

    # Watch container health so a restart loop is reported instead of showing as
    # “running” only when somebody opens the Packages window.
    from backend.services.package_health_service import (
        start_health_monitor as _start_package_health,
        stop_health_monitor as _stop_package_health,
    )

    _start_package_health()

    # Probe running `runtime: venv` services too (#456): a wedged process whose
    # health port stopped answering gets one deduped event and a bounded restart
    # instead of a dead UI until somebody notices.
    from backend.services.package_runtime import (
        start_liveness_monitor as _start_package_liveness,
        stop_liveness_monitor as _stop_package_liveness,
    )

    _start_package_liveness()

    # Memory-pressure guard (services/pressure_guard.py): turns "the box is
    # nearly out of memory" into a pause of heavy work before systemd-oomd or
    # the kernel picks a victim.
    from backend.services import pressure_guard as _pressure_guard
    from backend.services import startup_guard as _startup_guard

    await _pressure_guard.start()
    # One stats snapshot for every /ws/stats client instead of one per tab.
    from backend.routers.system import start_stats_sampler as _start_stats_sampler

    await _start_stats_sampler()
    # Report a previous run that did not stop cleanly (killed / power loss).
    _startup_guard.check_previous_run()

    _warn_insecure_config()

    logger.info("=" * 60)
    logger.info("EthOS NAS starting on %s:%s", settings.HOST, settings.PORT)
    logger.info("=" * 60)
    yield
    # Signal shutdown first and stop every child process right away: uvicorn
    # only reaches this teardown once all connections have drained, and a
    # long-lived stream (music proxy, camera MJPEG, transcode) used to keep the
    # process busy past systemd's deadline. The flag also stops the package
    # supervisor from respawning children and the render queue from starting a
    # new ffmpeg (services/shutdown_state.py).
    from backend.services import shutdown_state as _shutdown_state

    _shutdown_state.request()
    from backend.services import package_runtime as _package_runtime_stop

    await _package_runtime_stop.shutdown_all()
    from backend.services import video_hls as _video_hls

    await _video_hls.MANAGER.stop_all()
    from backend.services import video_render as _video_render

    await _video_render.MANAGER.stop_all()
    from backend.services import pressure_guard as _pressure_guard_stop

    await _pressure_guard_stop.stop()
    from backend.routers.system import stop_stats_sampler as _stop_stats_sampler

    await _stop_stats_sampler()
    _teardown_log_broadcaster()
    await stop_backup_scheduler()
    from backend.services import share_snapshots as _share_snapshots_stop

    await _share_snapshots_stop.stop_scheduler()
    await stop_download_engine()
    stop_watch_folder()
    from backend.services import watch_rules as _watch_rules_stop

    _watch_rules_stop.stop_watch_rules()
    await stop_health_monitor()
    from backend.services import shutdown_policy_service as _shutdown_policy_stop

    await _shutdown_policy_stop.stop_checker()
    from backend.services import power_schedule_service as _power_schedule_stop

    await _power_schedule_stop.stop_calendar_checker()
    await stop_net_stats_sampler()
    from backend.services import traffic_accounting_service as _traffic_accounting_stop

    await _traffic_accounting_stop.stop_traffic_accounting_sampler()
    from backend.services import ddns_service as _ddns_service_stop

    await _ddns_service_stop.stop_checker()
    await stop_retention_sweeper()
    from backend.services.metrics_history_service import stop_metrics_sampler as _stop_metrics_sampler

    await _stop_metrics_sampler()
    await stop_autoban()
    await stop_update_checker()
    await stop_os_update_checker()
    await stop_os_image_checker()
    await _stop_package_updates()
    await _stop_package_health()
    await _stop_package_liveness()
    from backend.services.camera_service import stop_all_recordings
    from backend.services.task_registry import shutdown as shutdown_tasks

    await shutdown_tasks()
    stop_all_motion_threads()
    _stopped_recs = stop_all_recordings()
    if _stopped_recs:
        logger.info("Surveillance: %d recording(s) stopped", _stopped_recs)
    # Last: a clean stop removes the marker, so the next start does not report
    # a kill (services/startup_guard.py).
    from backend.services import startup_guard as _startup_guard_done

    _startup_guard_done.mark_clean()
    logger.info("EthOS NAS shutting down")


app = FastAPI(
    title="EthOS NAS",
    description="Self-hosted Linux NAS management interface",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    # Honour ETHOS_CORS_ORIGINS in production. Development (ETHOS_DEBUG) used
    # to allow a bare wildcard; since the JWT is also accepted from a cookie
    # that would let any origin ride an authenticated session, dev now allows
    # loopback origins on any port via regex instead — never `*`
    # (audit S6 follow-up).
    allow_origins=[] if settings.DEBUG else settings.ALLOWED_ORIGINS,
    allow_origin_regex=(r"http://(localhost|127\.0\.0\.1)(:\d+)?" if settings.DEBUG else None),
    allow_credentials=not settings.DEBUG,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Auth middleware — require JWT on every /api/* except login ────────────────


async def _get_token(request: Request) -> Optional[str]:
    """Extract Bearer token from Authorization header, cookie, or query param."""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    # Fallback: the named session cookie set by POST /api/auth/login (audit
    # S9). Matched by name, never by value shape — an arbitrary `eyJ…` cookie
    # from a sibling origin must not ride along as a credential.
    cookie_token = request.cookies.get("ethos_token")
    if cookie_token:
        return cookie_token.strip()
    # Fallback: query param `token=` (used by direct browser navigation — downloads, zip)
    q = request.query_params.get("token", "")
    if q:
        return q.strip()
    # Fallback for older app builds that appended a second `?token=...` to URLs
    # which already had a query string (e.g. /api/files/download?path=...?token=...).
    # The key then lands inside another param's value, so scan the raw query.
    m = re.search(r"ethos_[a-f0-9]{48}", request.url.query or "")
    if m:
        return m.group(0)
    return None


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Require valid JWT on every /api/* route except login."""
    # Starsze buildy apki dopisywały "?token=..." do URL-i, która już miała query
    # string (np. /api/files/download?path=/.../app.apk?token=...). Klucz trafiał do
    # wartości innego parametru → 401 + uszkodzony path. Normalizujemy drugi "?"
    # na "&", żeby token był poprawnym parametrem, a path pozostał czysty.
    qs = request.scope.get("query_string", b"").decode() or ""
    idx = qs.find("?token=")
    if idx > 0:
        request.scope["query_string"] = (qs[:idx] + "&token=" + qs[idx + len("?token=") :]).encode()

    path = request.url.path

    # Allow these without token.
    # NOTE: file-serving endpoints (/api/files/raw, /download, /thumbnail,
    # /video-thumbnail) are intentionally NOT public — they accept an absolute
    # path and would allow anonymous arbitrary file reads (e.g. /etc/passwd).
    # Clients pass the JWT via `?token=` query param (see _get_token below),
    # which works for <img>/<video>/download links that can't set headers.
    # EXACT public paths only. Matching with `startswith` against a router
    # prefix is how /api/smart and /api/ethos-nas-service ended up fully
    # unauthenticated (anyone could start/stop/disable the NAS daemon).
    public_paths = {
        "/api/auth/login",
        # First-run setup: a flashed appliance has no account yet, so the
        # wizard has to work before anyone can log in. Both handlers read
        # /etc/ethos-nas/setup.json themselves and stop answering the moment it
        # is marked claimed; /status never reveals the code.
        "/api/setup/status",
        "/api/setup/claim",
        "/api/app/version",
        "/api/packages/desktop-icons",
        "/api/push/key",
        "/docs",
        "/docs/oauth2-redirect",
        "/openapi.json",
        "/favicon.ico",
        # PWA plumbing (TODO.md P3-14): the browser fetches both *before* the
        # user has a token — while the login overlay is up — and neither reveals
        # anything (a static JSON manifest and the worker script).
        "/manifest.webmanifest",
        "/sw.js",
        # Sticky Notes PWA (the notes package's mobile capture surface). The
        # page and its manifest are fetched before sign-in; the page then uses
        # the normal JWT login and calls the package proxy with a token.
        "/notes",
        "/notes/",
        "/manifest-notes.webmanifest",
        # Videos PWA (phone library + offline downloads). Same rules: the page
        # and manifest load before sign-in, every API call needs the JWT.
        "/videos",
        "/videos/",
        "/manifest-videos.webmanifest",
        # Music PWA (the phone player; replaces the retired Music APK). Same
        # rules: the page and manifest are fetched before sign-in, while every
        # /api/music/* call still requires the JWT.
        "/music",
        "/music/",
        "/manifest-music.webmanifest",
        # Books PWA (the phone reader/player for the Books package). Same
        # rules: the page and manifest load before sign-in; the package proxy
        # and /api/files/raw still require the JWT.
        "/books",
        "/books/",
        "/manifest-books.webmanifest",
        # Terminal PWA (installable browser terminal, issue #4). Same rules:
        # the page and manifest load before sign-in; the terminal WebSocket
        # and /api/terminal/options still require an admin JWT.
        "/terminal",
        "/terminal/",
        "/manifest-terminal.webmanifest",
        # Share target PWA
        "/share",
        "/share/",
    }
    if path in public_paths:
        return await call_next(request)

    # Deliberate public *prefixes*. Each one authenticates internally:
    #   • /api/share-links/public/<token> — unguessable 128-bit token,
    #     traversal-checked in share_links.py::_safe_child
    #   • /api/downloads/qb — qBittorrent-compatible API used by Sonarr/Radarr;
    #     every handler except app/version calls qb_compat._require_auth (SID)
    if path.startswith("/api/share-links/public/"):
        return await call_next(request)
    if path == "/api/downloads/qb" or path.startswith("/api/downloads/qb/"):
        return await call_next(request)
    #   • /dav/* — WebDAV (#513); routers/webdav.py authenticates every request
    #     with HTTP Basic → PAM before touching the filesystem. Never move this
    #     into the exact public_paths set.
    if path == "/dav" or path.startswith("/dav/"):
        return await call_next(request)

    # Static files and SPA catch-all are also public
    if path.startswith("/static/") or path.startswith("/assets/"):
        return await call_next(request)

    if path == "/":
        return await call_next(request)

    # All other /api/* require a valid token
    token = await _get_token(request)
    from backend.routers.auth import _verify_token

    payload = _verify_token(token or "")
    if not payload and token and token.startswith("ethos_"):
        # API key auth (per-user keys, e.g. EthOS Moments Android app).
        # Keys are long-lived — no expiry check.
        from backend.routers.auth_pam import find_user_by_api_key
        from backend.services import users_store as _users_store_epoch

        user = find_user_by_api_key(token)
        if user:
            payload = {
                "sub": str(user.get("id", "")),
                "username": user["username"],
                "role": user.get("role", "user"),
                # Carry the account's current epoch so the revocation check
                # below applies to API-key sessions too (audit S8).
                "e": _users_store_epoch.token_epoch_of(user),
            }
    if not payload:
        return JSONResponse(
            status_code=401,
            content={"detail": "Authentication required"},
        )

    # The registry is authoritative for accounts it knows: a disabled/deleted
    # record rejects the request immediately (a 24 h JWT would otherwise outlive
    # the account) and a role change applies on the next request, not on the
    # next login. Tokens minted for unregistered names (tests, first-boot) keep
    # their claimed role.
    from backend.services import users_store

    record = users_store.find_username(str(payload.get("username") or ""))
    if record is not None:
        if not users_store.is_active(record):
            return JSONResponse(
                status_code=401,
                content={"detail": "Account is disabled"},
            )
        # Token-epoch revocation (audit S8): a token issued before the last
        # password change / key rotation no longer matches the account's
        # current epoch and is rejected, even though its signature is valid.
        try:
            token_epoch = int(payload.get("e") or 0)
        except (TypeError, ValueError):
            token_epoch = 0
        if token_epoch != users_store.token_epoch_of(record):
            logger.info(
                "Rejected revoked token for %s (epoch %d != %d)",
                payload.get("username"),
                token_epoch,
                users_store.token_epoch_of(record),
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Session revoked — please log in again"},
            )
        payload = dict(payload)
        payload["role"] = str(record.get("role") or "user")
        payload["sub"] = str(record.get("id") or payload.get("sub") or "")

    # Per-session revocation (#187): the fine layer next to the account-wide
    # token epoch above. A jti present in the session registry with a
    # revoked_at is rejected immediately; an unknown jti (tokens minted before
    # the registry existed) passes — the epoch layer still covers those.
    from backend.services import session_service

    jti = str(payload.get("jti") or "")
    if jti:
        if session_service.is_revoked(jti):
            logger.info(
                "Rejected revoked session %s… for %s",
                jti[:8],
                payload.get("username"),
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Session revoked — please log in again"},
            )
        session_service.touch(jti)

    # Attach user info to request state for downstream use
    request.state.current_user = payload
    return await call_next(request)


@app.middleware("http")
async def frontend_cache_middleware(request: Request, call_next):
    """Force browser revalidation for frontend assets.

    StaticFiles/FileResponse emit no Cache-Control, so browsers fall back to
    heuristic caching and may keep serving stale JS/HTML long after a deploy —
    users silently run old frontend code (e.g. a fixed terminal resize staying
    broken in their tab). no-cache makes the browser revalidate on every load;
    unchanged files still cost only a cheap 304 via ETag.
    """
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    # The package icon proxy sets its own long max-age: icons are immutable
    # per URL in practice and revalidating every desktop icon on each load is
    # pure overhead (the backend serves them from a disk cache anyway).
    if request.url.path == "/api/packages/icon":
        return response
    if "javascript" in ctype or "text/html" in ctype or "text/css" in ctype or "image/" in ctype or "font/" in ctype:
        response.headers["Cache-Control"] = "no-cache"
    # The module graph root must never be stale: a cached app.js that still
    # imports a module removed by an upgrade 404s, the whole graph fails to
    # evaluate and the desktop silently stops working (incident 2026-11-15).
    if request.url.path == "/static/app.js" or "text/html" in ctype:
        response.headers["Cache-Control"] = "no-store"
    return response


# Security headers (audit S6). Registered last so it wraps the auth middleware
# and stamps every response — including 401s. `setdefault` keeps per-route
# overrides (e.g. the sandbox CSP on raw file downloads in files.py) intact.
#
# CSP notes:
#   • script-src/style-src keep 'unsafe-inline' until the inline scripts and
#     styles are extracted out of index.html (TODO P3-10); tighten afterwards.
#   • localhost/127.0.0.1 with any port: packages may serve their UI from a
#     manifest-declared loopback port that the shell iframes directly, and
#     media/connect flows may touch those engines. Tighten once every package
#     UI moves behind the same-origin core proxy (/api/packages/<id>/ui/…).
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # blunts ?token= leakage via Referer
    "X-Frame-Options": "SAMEORIGIN",  # legacy fallback for frame-ancestors
    "Content-Security-Policy": (
        "default-src 'self'; "
        # blob: allows dynamic import() of package UI modules loaded as object
        # URLs (app.js _renderNativePackage, core/package-ribbon.js).
        "script-src 'self' 'unsafe-inline' blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self' ws: wss: "
        "http://localhost:* http://127.0.0.1:* https://localhost:* https://127.0.0.1:*; "
        "media-src 'self' blob: http://localhost:* http://127.0.0.1:*; "
        "worker-src 'self' blob:; "
        "manifest-src 'self'; "
        "frame-src 'self' blob: "
        "http://localhost:* http://127.0.0.1:* https://localhost:* https://127.0.0.1:*; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'self'"
    ),
}


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


# ── API rate limiting middleware (audit #555) ────────────────────────────────


@app.middleware("http")
async def api_rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    # Skip public paths and prefixes
    public_paths = {
        "/api/auth/login",
        "/api/setup/status",
        "/api/setup/claim",
        "/api/app/version",
        "/api/packages/desktop-icons",
        "/api/push/key",
        "/docs",
        "/docs/oauth2-redirect",
        "/openapi.json",
        "/favicon.ico",
        "/manifest.webmanifest",
        "/sw.js",
        "/notes",
        "/notes/",
        "/manifest-notes.webmanifest",
        "/videos",
        "/videos/",
        "/manifest-videos.webmanifest",
        "/music",
        "/music/",
        "/manifest-music.webmanifest",
        "/books",
        "/books/",
        "/manifest-books.webmanifest",
        "/terminal",
        "/terminal/",
        "/manifest-terminal.webmanifest",
    }
    if path in public_paths:
        return await call_next(request)
    if (
        path.startswith("/api/share-links/public/")
        or path.startswith("/api/downloads/qb")
        or path.startswith("/dav/")
        or path == "/dav"
    ):
        return await call_next(request)
    if not path.startswith("/api/"):
        return await call_next(request)
    # Skip rate limiting for authenticated requests
    auth_header = request.headers.get("authorization", "")
    cookie_token = request.cookies.get("ethos_token")
    query_token = request.query_params.get("token")
    # Verify tokens before skipping rate limit
    token_valid = False
    try:
        from backend.routers.auth import _verify_token
    except Exception:
        _verify_token = None
    if auth_header:
        token = auth_header.removeprefix("Bearer ").strip()
        if _verify_token and _verify_token(token):
            token_valid = True
    if not token_valid and cookie_token:
        if _verify_token and _verify_token(cookie_token):
            token_valid = True
    if not token_valid and query_token:
        if _verify_token and _verify_token(query_token):
            token_valid = True
    if token_valid:
        return await call_next(request)
    client_ip = request.client.host if request.client else "unknown"
    # Cleanup old entries
    _api_rate_cleanup(client_ip)
    if _api_rate_limited(client_ip):
        logger.warning("Rate limit exceeded for IP %s on path %s", client_ip, path)
        return JSONResponse(status_code=429, content={"detail": "Too Many Requests"})
    _api_rate_record(client_ip)
    return await call_next(request)


# ── API routers ───────────────────────────────────────────────────────────────
app.include_router(system_router, prefix="/api/system", tags=["System"])
app.include_router(system_update_router, prefix="/api/system/update", tags=["System"])
app.include_router(system_os_update_router, prefix="/api/system/os-update", tags=["System"])
app.include_router(system_os_image_router, prefix="/api/system/os-image", tags=["System"])
app.include_router(processes_router, prefix="/api/processes", tags=["Processes"])
app.include_router(logs_router, prefix="/api/logs", tags=["Logs"])
app.include_router(audit_router, prefix="/api/audit", tags=["Audit"])
app.include_router(power_router, prefix="/api/power", tags=["Power"])
app.include_router(disk_power_router, prefix="/api/storage/disks/power", tags=["Storage"])
app.include_router(docker_router, prefix="/api", tags=["Docker"])
app.include_router(storage_router, prefix="/api/storage", tags=["Storage"])
app.include_router(network_router, prefix="/api/network", tags=["Network"])
app.include_router(ddns_router, prefix="/api/ddns", tags=["DDNS"])
app.include_router(access_control_router, prefix="/api/security", tags=["Security"])
app.include_router(security_advisor_router, prefix="/api/security/advisor", tags=["Security Advisor"])
app.include_router(files_router, prefix="/api/files", tags=["Files"])
app.include_router(file_ops_router, prefix="/api/files", tags=["File Operations"])
app.include_router(files_extract_router, prefix="/api/files", tags=["Files Extract"])
app.include_router(files_favorites_router, prefix="/api/files", tags=["Files Favorites"])
app.include_router(files_media_router, prefix="/api/files", tags=["Files Media"])
app.include_router(files_search_router, prefix="/api/files", tags=["Files Search"])
app.include_router(files_content_search_router, prefix="/api/files", tags=["Files Content Search"])
app.include_router(files_trash_router, prefix="/api/files", tags=["Files Trash"])
app.include_router(files_versions_router, prefix="/api/files", tags=["Files Versions"])
app.include_router(files_transcode_router, prefix="/api/files", tags=["Files Transcode"])
app.include_router(files_upload_router, prefix="/api/files", tags=["Files Upload"])
app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(webauthn_router, prefix="/api/auth/webauthn", tags=["Auth"])
app.include_router(users_router, prefix="/api/users", tags=["Users"])
app.include_router(groups_router, prefix="/api/groups", tags=["Groups"])
app.include_router(setup_router, prefix="/api/setup", tags=["Setup"])
app.include_router(backup_router, prefix="/api/backup", tags=["Backup"])
app.include_router(endpoint_backup_router, prefix="/api/endpoint-backup", tags=["Endpoint Backup"])
# NFS must be registered before the Samba shares router: /api/shares/{name}
# would otherwise capture /api/shares/nfs* paths. Same for WebDAV (#513).
app.include_router(nfs_router, prefix="/api/shares/nfs", tags=["NFS Shares"])
app.include_router(webdav_admin_router, prefix="/api/shares/webdav", tags=["WebDAV"])
# The DAV endpoint itself: /dav/<share>/... — Basic-auth → PAM inside the
# router (see the middleware's deliberate-prefix note).
app.include_router(webdav_dav_router, prefix="/dav", tags=["WebDAV"])
app.include_router(shares_router, prefix="/api/shares", tags=["Shares"])
app.include_router(shares_recycle_router, prefix="/api/shares", tags=["Shares Recycle"])
app.include_router(share_snapshots_router, prefix="/api/snapshots", tags=["Share Snapshots"])
app.include_router(snapshot_replication_router, prefix="/api/snapshots/replication", tags=["Snapshot Replication"])
app.include_router(packages_router, prefix="/api/packages", tags=["Packages"])
app.include_router(gallery_router, prefix="/api/gallery", tags=["Gallery"])
app.include_router(moments_router, prefix="/api/moments", tags=["Highlights"])
app.include_router(downloads_router, prefix="/api/downloads", tags=["Downloads"])
app.include_router(qb_compat_router, prefix="/api/downloads/qb/api", tags=["qBittorrent Compat"])
app.include_router(qb_compat_v2_router, prefix="/api/downloads/qb/api/v2", tags=["qBittorrent Compat v2"])
app.include_router(smart_router, prefix="/api/smart", tags=["SMART"])
app.include_router(systemd_router, prefix="/api/systemd", tags=["Systemd"])
app.include_router(ethos_service_router, prefix="/api/ethos-nas-service", tags=["EthOS Service"])
app.include_router(cron_router, prefix="/api/cron", tags=["Cron"])
app.include_router(tasks_router, prefix="/api/tasks", tags=["Tasks"])
app.include_router(music_router, prefix="/api/music", tags=["Music"])
app.include_router(video_station_router, prefix="/api/videos", tags=["Videos"])
app.include_router(sync_router, prefix="/api/sync", tags=["Sync"])
app.include_router(sync_client_router, prefix="/api/sync/client", tags=["Sync Client"])
app.include_router(cloud_sync_router, prefix="/api/cloud-sync", tags=["Cloud Sync"])
app.include_router(updates_router, prefix="/api/app", tags=["App Updates"])
app.include_router(disk_clean_router, prefix="/api/disk-clean", tags=["Disk Cleaner"])
app.include_router(notifications_router, prefix="/api/notifications", tags=["Notifications"])
app.include_router(health_router, prefix="/api/health", tags=["Health"])
app.include_router(health_report_router, prefix="/api/health", tags=["Health Report"])
app.include_router(surveillance_router, prefix="/api/surveillance", tags=["Cameras"])
app.include_router(share_links_router, prefix="/api/share-links", tags=["Share Links"])
app.include_router(sharing_router, prefix="/api/sharing", tags=["Sharing"])
app.include_router(s2s_vpn_router, prefix="", tags=["S2S VPN"])
app.include_router(editor_router, prefix="/api/editor", tags=["Code Editor"])
app.include_router(editor_ssh_router, prefix="/api/editor/ssh", tags=["Editor SSH"])
app.include_router(appearance_router, prefix="/api/appearance", tags=["Appearance"])
app.include_router(certificates_router, prefix="/api/certificates", tags=["Certificates"])
app.include_router(remote_access_router, prefix="/api/remote-access", tags=["Remote Access"])
app.include_router(metrics_router, prefix="/api/metrics", tags=["Metrics"])
app.include_router(migration_assistant_router, prefix="/api/migration/assistant", tags=["Migration Assistant"])
app.include_router(sftp_router, prefix="/api/sftp", tags=["SFTP"])
app.include_router(watch_rules_router, prefix="/api/watch-rules", tags=["Watch Rules"])
app.include_router(fim_router, prefix="/api/fim", tags=["FIM"])
app.include_router(snmp_router, prefix="/api/snmp", tags=["SNMP"])
app.include_router(push_router, tags=["Push"])

# ── WebSocket routes (mounted directly — no prefix conflict with HTTP) ────────
app.include_router(terminal_router, tags=["Terminal"])
# Editor SSH terminal proxy (#314): /ws/terminal-ssh/{host_id} — saved hosts
# only, per-user JWT auth (not admin-only: it is a shell on a remote box).
app.include_router(editor_ssh_terminal_router, tags=["Editor SSH Terminal"])
# MUST be registered before docker_logs: `/ws/logs/system` is a static route in
# the same router, and the legacy `/ws/logs/{container}` shim below must not
# swallow it.
app.include_router(logs_ws_router, tags=["Logs"])
app.include_router(docker_logs_router, tags=["Docker"])
app.include_router(file_events_router, tags=["File Events"])
app.include_router(notifications_ws_router, tags=["Notifications"])
app.include_router(surveillance_ws_router, tags=["Cameras"])
app.include_router(stats_ws_router, tags=["System"])


# ── Frontend (SPA) ────────────────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")

if (FRONTEND_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")


@app.get("/", include_in_schema=False)
async def serve_index() -> FileResponse:
    """Serve the SPA shell."""
    return FileResponse(str(FRONTEND_DIR / "index.html"))


@app.get("/share", include_in_schema=False)
async def serve_share() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "share.html"), media_type="text/html")


@app.post("/share", include_in_schema=False)
async def share_target_post(request: Request) -> dict:
    from fastapi import HTTPException
    import os
    import asyncio
    from backend.routers.auth import _verify_token

    token = await _get_token(request)
    payload = _verify_token(token or "")
    if not payload:
        raise HTTPException(status_code=401, detail="Authentication required")
    username = payload.get("username", "")
    form = await request.form()
    title = form.get("title")
    text = form.get("text")
    url = form.get("url")
    files = form.getlist("files")
    saved = []
    from pathlib import Path
    import uuid

    base_dir = Path("/home") / username / "Downloads"
    if not base_dir.is_dir():
        base_dir = Path("/tmp")
    base_dir.mkdir(parents=True, exist_ok=True)
    from starlette.datastructures import UploadFile

    MAX_SHARE_FILE_SIZE = 100 * 1024 * 1024  # 100 MiB
    for f in files:
        if isinstance(f, UploadFile) and f.filename:
            raw_name = f.filename
            safe_name = os.path.basename(raw_name.replace("\\", "/"))
            if not safe_name or safe_name in (".", ".."):
                continue
            dest = base_dir / safe_name
            if dest.exists():
                dest = base_dir / f"{uuid.uuid4().hex[:8]}_{safe_name}"
            try:
                dest_resolved = Path(dest).resolve()
                base_resolved = Path(base_dir).resolve()
                if not dest_resolved.is_relative_to(base_resolved):
                    continue
            except Exception:
                continue
            tmp_dest = dest_resolved.with_name(dest_resolved.name + ".part")
            bytes_written = 0
            try:
                with open(tmp_dest, "wb") as out:
                    while True:
                        chunk = await f.read(1024 * 1024)
                        if not chunk:
                            break
                        bytes_written += len(chunk)
                        if bytes_written > MAX_SHARE_FILE_SIZE:
                            try:
                                await asyncio.to_thread(os.remove, tmp_dest)
                            except OSError:  # best-effort cleanup — nothing to report
                                pass
                            raise HTTPException(status_code=413, detail="File too large")
                        await asyncio.to_thread(out.write, chunk)
                await asyncio.to_thread(os.replace, tmp_dest, dest_resolved)
                saved.append(str(dest_resolved))
            except HTTPException:
                raise
            except Exception:
                try:
                    await asyncio.to_thread(os.remove, tmp_dest)
                except OSError:  # best-effort cleanup — nothing to report
                    pass
                continue
    download_added = False
    if url:
        # Simple direct download for URLs (text/URL share)
        try:
            import urllib.request
            import urllib.parse
            import asyncio
            import socket
            from backend.services.download_urls import is_blocked_ip

            url_str = str(url)
            parsed = urllib.parse.urlparse(url_str)
            # Validate scheme
            if parsed.scheme.lower() not in ("http", "https"):
                raise HTTPException(status_code=400, detail="Only http/https URLs are allowed")
            # Validate host presence
            host = parsed.hostname
            if not host:
                raise HTTPException(status_code=400, detail="URL must include a host")
            # Resolve DNS and reject private/loopback/link-local IPs
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError as exc:
                raise HTTPException(status_code=400, detail=f"Cannot resolve download host: {exc}") from exc
            for info in infos:
                ip = str(info[4][0])
                if is_blocked_ip(ip):
                    raise HTTPException(
                        status_code=400,
                        detail="Downloads from private, loopback or link-local addresses are not allowed",
                    )
            # Derive filename from URL
            fname = os.path.basename(parsed.path) or "shared_file"
            fname = fname.split("?")[0]
            if not fname:
                fname = f"shared_{uuid.uuid4().hex[:8]}"
            dest = base_dir / fname
            # Avoid overwrite
            if dest.exists():
                dest = base_dir / f"{uuid.uuid4().hex[:8]}_{fname}"

            MAX_SHARE_URL_SIZE = 100 * 1024 * 1024  # 100 MiB
            DOWNLOAD_TIMEOUT = 30  # seconds

            def _download():
                with urllib.request.urlopen(url_str, timeout=DOWNLOAD_TIMEOUT) as resp:
                    total = 0
                    with open(dest, "wb") as out:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > MAX_SHARE_URL_SIZE:
                                try:
                                    os.remove(dest)
                                except OSError:  # best-effort cleanup — nothing to report
                                    pass
                                raise ValueError("File too large")
                            out.write(chunk)
                return str(dest)

            saved_file = await asyncio.wait_for(asyncio.to_thread(_download), timeout=DOWNLOAD_TIMEOUT + 10)
            saved.append(saved_file)
            download_added = True
        except HTTPException:
            raise
        except Exception as exc:
            # Log error for diagnostics
            import logging

            logging.getLogger("ethos-nas.routers.share").error("URL download failed %s: %s", str(url), exc)
            download_added = False
    # Save text/title as .txt if present
    if text or title:
        try:
            content = str(title or "") + "\n" + str(text or "")
            txt_name = f"shared_{uuid.uuid4().hex[:8]}.txt"
            txt_path = base_dir / txt_name

            def _write_text():
                with open(txt_path, "w", encoding="utf-8") as tf:
                    tf.write(content)

            await asyncio.to_thread(_write_text)
            saved.append(str(txt_path))
        except Exception as exc:
            import logging

            logging.getLogger("ethos-nas.routers.share").error("Text save failed: %s", exc)
    return {
        "status": "ok",
        "files_saved": saved,
        "download_added": download_added,
        "title": title,
        "text": text,
        "url": url,
    }


# PWA plumbing (TODO.md P3-14). Both files must live at the origin root: a
# service worker's scope is its own directory, and browsers expect the manifest
# at a stable path. The catch-all below would otherwise answer with index.html.
@app.get("/manifest.webmanifest", include_in_schema=False)
async def web_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest.webmanifest"), media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    return FileResponse(
        str(FRONTEND_DIR / "sw.js"),
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            # The worker itself must never be served from a cache, or an update
            # could be invisible for a day.
            "Cache-Control": "no-cache, max-age=0",
        },
    )


# Sticky Notes PWA. `/notes` is a standalone capture surface for the
# `ethos-sticky-notes` package (installable on phones, offline queue, Web Push).
# It is deliberately a separate HTML entry: the desktop shell is too heavy for
# a phone and the page must load before the user has a token.
@app.get("/notes", include_in_schema=False)
async def serve_notes() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "notes.html"), media_type="text/html")


@app.get("/notes/", include_in_schema=False)
async def serve_notes_slash() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "notes.html"), media_type="text/html")


@app.get("/manifest-notes.webmanifest", include_in_schema=False)
async def notes_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest-notes.webmanifest"), media_type="application/manifest+json")


# Videos PWA: the phone counterpart of the Video Station package. A separate
# HTML entry (like /notes) because the desktop shell is the wrong tool on a
# phone and this page must load before the user has a token.
@app.get("/videos", include_in_schema=False)
async def serve_videos() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "videos.html"), media_type="text/html")


@app.get("/videos/", include_in_schema=False)
async def serve_videos_slash() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "videos.html"), media_type="text/html")


@app.get("/manifest-videos.webmanifest", include_in_schema=False)
async def videos_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest-videos.webmanifest"), media_type="application/manifest+json")


# Music PWA: the phone counterpart of the Music app package and the replacement
# for the EthOS Music Android APK. A separate HTML entry (like /notes and
# /videos) because the desktop shell is unusable on a phone and the page has to
# load before the user has a token.
@app.get("/music", include_in_schema=False)
async def serve_music() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "music.html"), media_type="text/html")


@app.get("/music/", include_in_schema=False)
async def serve_music_slash() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "music.html"), media_type="text/html")


@app.get("/manifest-music.webmanifest", include_in_schema=False)
async def music_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest-music.webmanifest"), media_type="application/manifest+json")


# Books PWA: the phone counterpart of the Books package (audiobooks in the
# background, EPUB/PDF reading, offline downloads). A separate HTML entry like
# /notes, /videos and /music — the desktop shell is unusable on a phone and the
# page has to load before the user has a token.
@app.get("/books", include_in_schema=False)
async def serve_books() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "books.html"), media_type="text/html")


@app.get("/books/", include_in_schema=False)
async def serve_books_slash() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "books.html"), media_type="text/html")


@app.get("/manifest-books.webmanifest", include_in_schema=False)
async def books_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest-books.webmanifest"), media_type="application/manifest+json")


# Terminal PWA: the installable standalone terminal (issue #4, docs/terminal-pwa.md).
# A separate HTML entry like /notes — the desktop shell is a window manager and
# cannot be pinned as an app. The page reuses the admin-only WS /ws/terminal/*.
@app.get("/terminal", include_in_schema=False)
async def serve_terminal() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "terminal.html"), media_type="text/html")


@app.get("/terminal/", include_in_schema=False)
async def serve_terminal_slash() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "terminal.html"), media_type="text/html")


@app.get("/manifest-terminal.webmanifest", include_in_schema=False)
async def terminal_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest-terminal.webmanifest"), media_type="application/manifest+json")


@app.get("/{full_path:path}", include_in_schema=False)
async def catch_all(full_path: str):
    """SPA catch-all — index.html for unknown paths, but a proper 404 JSON for
    unknown API routes (HTML there breaks clients expecting JSON)."""
    if full_path == "api" or full_path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    return FileResponse(str(FRONTEND_DIR / "index.html"))
