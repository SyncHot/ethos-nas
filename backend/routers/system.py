# pi-lens import check fix - updated
"""EthOS NAS — System Metrics Router

REST:
- GET  /api/system/status        — one-shot snapshot
- POST /api/system/restart       — graceful uvicorn restart via os.execv
- POST /api/system/shutdown      — sudo systemctl reboot|shutdown (requires confirm)

WebSocket:
- WS /ws/stats            — stream metrics every 2 s
"""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time as _time
from pathlib import Path
from typing import Optional

import psutil
from fastapi import (  # pyright: ignore[reportMissingImports]
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field  # pyright: ignore[reportMissingImports]

from backend.config import APP_VERSION, INSTALL_DIR, settings
from backend.services import json_store
from backend.services.net_utils import port_is_listening
from backend.routers.auth import require_admin

logger = logging.getLogger("ethos-nas.routers.system")
router = APIRouter()
# Separate root-level router for the stats WebSocket. The REST `router` is
# mounted under /api/system, which would push this WS to /api/system/ws/stats;
# the frontend (and every other WS in the app) expects it at /ws/stats.
stats_ws_router = APIRouter()

_boot_time: float = psutil.boot_time()

# One shared sampler feeds every /ws/stats client. Before this, each open tab
# ran a full psutil snapshot in a thread every STATS_INTERVAL — four dashboards
# meant eight snapshots per second for identical data.
_stats_cache: dict = {"at": 0.0, "data": None}
_stats_task: Optional[asyncio.Task] = None


def _cgroup_memory() -> Optional[dict]:
    """Memory of the unit's own cgroup (v2), if the host exposes it."""
    try:
        rel = Path("/proc/self/cgroup").read_text(encoding="utf-8").strip()
        rel = rel.split("::")[-1].lstrip("/")
        base = Path("/sys/fs/cgroup") / rel
        return {
            "current": int((base / "memory.current").read_text(encoding="utf-8").strip()),
            "peak": int((base / "memory.peak").read_text(encoding="utf-8").strip()),
        }
    except (OSError, ValueError):
        return None


def _uptime_seconds() -> int:
    """Return seconds since system boot."""
    return int(_time.time() - _boot_time)


def _temperature() -> Optional[float]:
    """Return CPU temperature in °C, or None if unavailable."""
    try:
        temps = psutil.sensors_temperatures()
        for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz"):
            if key in temps and temps[key]:
                return round(temps[key][0].current, 1)
        for entries in temps.values():
            if entries:
                return round(entries[0].current, 1)
    except Exception:
        logger.debug("Temperature read failed", exc_info=True)
    return None


def collect_system_stats() -> dict:
    """Collect full system metrics via psutil.

    Returns a JSON-serialisable dict with CPU, memory, disk, network,
    temperature, uptime, and hostname.
    """
    stats: dict = {}

    stats["cpu_percent"] = psutil.cpu_percent(interval=0)
    stats["cpu_per_core"] = list(psutil.cpu_percent(percpu=True, interval=0))

    mem = psutil.virtual_memory()
    stats["memory"] = {
        "total": mem.total,
        "used": mem.used,
        "free": mem.free,
        "available": mem.available,
        "percent": mem.percent,
    }

    swap = psutil.swap_memory()
    stats["swap"] = {
        "total": swap.total,
        "used": swap.used,
        "free": swap.free,
        "percent": swap.percent,
    }
    try:
        from backend.services import pressure_guard

        stats["pressure"] = pressure_guard.snapshot()
    except Exception:  # noqa: BLE001 — a stats read must never fail on this
        logger.debug("Pressure snapshot failed", exc_info=True)
    stats["cgroup"] = _cgroup_memory()

    disk = psutil.disk_usage("/")
    stats["disk"] = {
        "device": "/",
        "total": disk.total,
        "used": disk.used,
        "free": disk.free,
        "percent": disk.percent,
    }

    net = psutil.net_io_counters()
    stats["network"] = {
        "bytes_sent": net.bytes_sent,
        "bytes_recv": net.bytes_recv,
        "packets_sent": net.packets_sent,
        "packets_recv": net.packets_recv,
    }

    stats["temperature"] = _temperature()
    stats["uptime_seconds"] = _uptime_seconds()
    stats["hostname"] = socket.gethostname()

    return stats


@router.get("/status")
async def get_system_status() -> dict:
    """Return a one-shot snapshot of all system metrics."""
    data = await asyncio.to_thread(collect_system_stats)
    try:
        from backend.routers.downloads import engine_ready

        data["download_engine_ready"] = engine_ready()
    except Exception:  # downloads router unavailable — not fatal
        logger.debug("Could not read download engine state", exc_info=True)
    # Hardware virtualization decides whether the `vmm` package can use KVM.
    data["virtualization"] = {"kvm": os.path.exists("/dev/kvm"), "device": "/dev/kvm"}
    # GPUs a package with `capabilities: ["dri"]`/`["nvidia"]` could use. The probe
    # is cached (60 s) and runs off the event loop because it may call `docker info`.
    try:
        from backend.services import gpu_host

        data["gpu"] = await asyncio.to_thread(gpu_host.probe)
    except Exception:  # noqa: BLE001 — a status snapshot must never fail on a probe
        logger.warning("GPU probe failed for the system status", exc_info=True)
    # Host capability descriptor for apps and packages (#730): the OS platform
    # and build identity, read from /etc/ethos-os/build-info.json when present.
    try:
        from backend.services import os_image_service

        data["capabilities"] = os_image_service.host_capabilities()
    except Exception:  # noqa: BLE001 — a status snapshot must never fail on a probe
        logger.warning("Host capabilities probe failed for the system status", exc_info=True)
    return data


@router.get("/ups", dependencies=[Depends(require_admin)])
async def get_ups_status() -> dict:
    """Read-only UPS status via NUT's `upsc` (#179).

    Admin-only surface (the Overview card is admin-gated too). A missing or
    unconfigured NUT answers a clean `{"available": false, "reason": ...}` —
    never a 500; the probe itself already swallows its failures, this guard is
    the last line so a status card can never take the dashboard down.
    """
    from backend.services import ups_service

    try:
        return await asyncio.to_thread(ups_service.probe)
    except Exception:  # noqa: BLE001 — the UPS card must never break Overview
        logger.error("UPS probe failed", exc_info=True)
        return {"available": False, "reason": "probe-failed"}


class _UpsSelfTestScheduleRequest(BaseModel):
    enabled: bool = False
    interval_days: int = 7


@router.get("/ups/self-test-schedule", dependencies=[Depends(require_admin)])
async def get_ups_self_test_schedule() -> dict:
    from backend.services import ups_self_test_service

    return ups_self_test_service.get_schedule()


@router.put("/ups/self-test-schedule", dependencies=[Depends(require_admin)])
async def put_ups_self_test_schedule(req: _UpsSelfTestScheduleRequest) -> dict:
    from backend.services import ups_self_test_service

    try:
        return ups_self_test_service.update_schedule(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


# ── Low-power auto-shutdown policy (#181) ────────────────────────────────────


class _ShutdownPolicyRequest(BaseModel):
    enabled: bool = False
    dry_run: bool = True
    battery_threshold_percent: int = 20
    load_threshold_percent: Optional[int] = None
    delay_seconds: int = 300
    action: str = "shutdown"


class _ShutdownPolicyTestRequest(BaseModel):
    """Optional synthetic UPS state — lets the decision path be demonstrated
    (and guard-tested) without a physical UPS. All fields optional; when any
    is given the probe is skipped and the state is marked ``synthetic``."""

    battery_percent: Optional[float] = None
    load_percent: Optional[float] = None
    status: Optional[str] = None


@router.get("/shutdown-policy", dependencies=[Depends(require_admin)])
async def get_shutdown_policy() -> dict:
    """Current auto-shutdown policy + last evaluation (#181). Admin only."""
    from backend.services import shutdown_policy_service

    return shutdown_policy_service.get_policy()


@router.put("/shutdown-policy", dependencies=[Depends(require_admin)])
async def put_shutdown_policy(req: _ShutdownPolicyRequest) -> dict:
    """Validate and persist the policy (json_store). Admin only; 403 for users."""
    from backend.services import shutdown_policy_service

    try:
        return shutdown_policy_service.update_policy(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/shutdown-policy/test", dependencies=[Depends(require_admin)])
async def test_shutdown_policy(req: _ShutdownPolicyTestRequest) -> dict:
    """Dry-run the policy decision path — never powers anything off (#181).

    Evaluates the stored policy against the live UPS state, or against a
    synthetic state when the request carries one (demo/test without hardware).
    The result is logged and emitted through the Notification Center; this
    endpoint contains no subprocess call by construction.
    """
    from backend.services import shutdown_policy_service, ups_service
    from backend.services.notifications_service import emit_event

    policy = shutdown_policy_service.get_policy()["policy"]
    synthetic = req.status is not None or req.battery_percent is not None or req.load_percent is not None
    if synthetic:
        ups_state = {
            "available": True,
            "synthetic": True,
            "status": (req.status or "OB DISCHRG").strip(),
            "battery_percent": req.battery_percent,
            "load_percent": req.load_percent,
        }
    else:
        try:
            ups_state = await asyncio.to_thread(ups_service.probe)
        except Exception:  # noqa: BLE001 — a broken probe is a clean evaluation, never a 500
            logger.error("Shutdown policy test probe failed", exc_info=True)
            ups_state = {"available": False, "reason": "probe-failed"}

    evaluation = shutdown_policy_service.evaluate_state(policy, ups_state)
    logger.info(
        "Shutdown policy test run (synthetic=%s): triggered=%s action=%s reasons=%s",
        synthetic,
        evaluation["triggered"],
        evaluation["action"],
        "; ".join(evaluation["reasons"]),
    )
    emit_event(
        "info" if not evaluation["triggered"] else "warning",
        "Auto-shutdown policy test run",
        f"{'Would ' + str(evaluation['action']) + ' the server' if evaluation['triggered'] else 'No action would be taken'}: "
        + "; ".join(evaluation["reasons"])
        + ". Dry-run — nothing was executed.",
        source="shutdown-policy",
        dedupe_key="shutdown-policy-test",
    )
    return {"dry_run": True, "executed": False, "policy": policy, "ups": ups_state, "evaluation": evaluation}


@stats_ws_router.websocket("/ws/stats")
async def ws_stats(websocket: WebSocket) -> None:
    """Stream system metrics as JSON every STATS_INTERVAL seconds."""
    # Validate JWT from query params before accepting connection
    token = websocket.query_params.get("token", "")
    from backend.routers.auth import _verify_token

    payload = _verify_token(token)
    if not payload:
        await websocket.close(code=4001, reason="Authentication required")
        return
    await websocket.accept()
    try:
        while True:
            data = _stats_cache.get("data")
            stale = data is None or _time.monotonic() - float(_stats_cache.get("at") or 0.0) > 3 * max(
                0.5, settings.STATS_INTERVAL
            )
            if stale:
                # Sampler not running (tests, early startup): compute directly.
                data = await asyncio.to_thread(collect_system_stats)
            await websocket.send_json(data)
            # Drain client keepalive frames ({"type":"ping"} heartbeats from
            # core/ws.js) so they do not pile up unread in this send-only
            # stream; the bounded wait doubles as the send tick (#105).
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=max(0.5, settings.STATS_INTERVAL))
            except asyncio.TimeoutError:
                pass  # no frame within the tick — expected on quiet clients
    except WebSocketDisconnect:
        logger.info("Stats WebSocket disconnected")
    except Exception as exc:
        logger.error("Stats WebSocket error: %s", exc)


async def _stats_loop() -> None:
    """Refresh the shared snapshot for every connected client."""
    while True:
        try:
            data = await asyncio.to_thread(collect_system_stats)
            _stats_cache.update({"at": _time.monotonic(), "data": data})
        except Exception:  # noqa: BLE001 — the sampler must outlive one bad read
            logger.error("System stats sampler failed", exc_info=True)
        await asyncio.sleep(max(0.5, settings.STATS_INTERVAL))


async def start_stats_sampler() -> None:
    global _stats_task
    from backend.services import task_registry

    if _stats_task is None or _stats_task.done():
        _stats_task = task_registry.spawn(_stats_loop(), name="system-stats-sampler")


async def stop_stats_sampler() -> None:
    global _stats_task
    task, _stats_task = _stats_task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass  # cancelled on purpose during teardown — nothing to report


# ── Lifecycle endpoints ──────────────────────────────────────────────────────


class _LifecycleRequest(BaseModel):
    action: str  # reboot | shutdown
    confirm: bool = False
    model_config = {"extra": "forbid"}


def _read_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def _reexec_argv() -> Optional[list]:
    """Return the argv list to re-exec uvicorn in place, or None if not possible.

    - ``python -m uvicorn ...``  → sys.argv[0] is ``.../site-packages/uvicorn/__main__.py``
    - ``.venv/bin/uvicorn ...``  → sys.argv[0] is the console-script executable itself
    """
    argv0 = sys.argv[0] if sys.argv else ""
    try:
        parts = Path(argv0).parts
    except OSError:
        return None
    if "uvicorn" in parts and Path(argv0).name == "__main__.py":
        return [sys.executable, "-m", "uvicorn"] + sys.argv[1:]
    if Path(argv0).name == "uvicorn":
        return list(sys.argv)
    return None


async def _stop_children_before_restart() -> None:
    """Stop processes `os.execv` would orphan (it skips the ASGI lifespan).

    Package services are direct children with their own loopback ports; left
    alive they make the new image's autostart fail with “port already in use”.
    Camera ffmpeg recordings are the same class of leak.
    """
    try:
        from backend.services import package_runtime

        await package_runtime.shutdown_all()
    except Exception:
        logger.error("Pre-restart package shutdown failed", exc_info=True)
    try:
        from backend.services.camera_service import stop_all_recordings

        # Bound the wait: os.execv must still run if the default executor is busy.
        stopped = await asyncio.wait_for(asyncio.to_thread(stop_all_recordings), timeout=5)
        if stopped:
            logger.info("Pre-restart: stopped %d camera recording(s)", stopped)
    except Exception:
        logger.error("Pre-restart recording stop failed", exc_info=True)
    # os.execv never runs the lifespan teardown — clear the unclean-stop marker
    # ourselves so the next image does not report a kill (services/startup_guard.py).
    try:
        from backend.services import startup_guard

        startup_guard.mark_clean()
    except Exception:
        logger.debug("Could not clear the startup marker", exc_info=True)


async def _perform_restart() -> None:
    """Actually restart the server. Runs in a background task, after the HTTP response is sent."""
    await _stop_children_before_restart()
    if "multiprocessing.spawn" in _read_cmdline(os.getpid()):
        # We are inside a uvicorn supervisor child (multiprocessing spawn context).
        if "--reload" in _read_cmdline(os.getppid()):
            # Dev mode: bump the mtime of a watched file — uvicorn's WatchFiles
            # reloader detects it and respawns this worker with the same sockets.
            os.utime(Path(__file__).resolve().parent.parent / "main.py")
            logger.info("Reload triggered via backend/main.py mtime bump (reloader will respawn)")
        else:
            # --workers mode: the supervisor health-check respawns dead workers.
            os.kill(os.getpid(), signal.SIGTERM)
    else:
        argv = _reexec_argv()
        if argv is None:
            raise RuntimeError(f"restart not supported for launch mode {sys.argv!r}")
        # Daemon mode: re-exec in place. PID and environment are preserved;
        # listening sockets carry CLOEXEC so the port is released.
        os.execv(argv[0], argv)


def _version_info() -> dict:
    """Build identity for the running server (git sha, frontend hash)."""
    import hashlib
    import subprocess as _sp
    from datetime import datetime, timezone

    root = Path(__file__).resolve().parent.parent.parent
    sha = ""
    try:
        sha = _sp.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except Exception:
        logger.debug("git rev-parse unavailable", exc_info=True)
    built_at = datetime.fromtimestamp(Path(__file__).stat().st_mtime, tz=timezone.utc).isoformat()
    fhash = ""
    try:
        fhash = hashlib.sha256((root / "frontend" / "static" / "app.js").read_bytes()).hexdigest()[:12]
    except OSError:
        logger.debug("frontend hash unavailable", exc_info=True)
    # OS build identity from /etc/ethos-os/build-info.json (#730): the
    # Settings → About card surfaces it; fields are empty on a source checkout.
    from backend.services import os_image_service

    return {
        "version": APP_VERSION,
        "git_sha": sha,
        "backend_built_at": built_at,
        "frontend_hash": fhash,
        "os": {"product": "EthOS OS", **os_image_service.os_identity()},
    }


def _doctor_checks() -> dict:
    """Read-only environment self-check: tools, permissions, secrets."""
    import shutil
    import tempfile

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "", hint: str = "", required: bool = True) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "hint": hint, "required": required})

    # Data directory writable
    try:
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=str(settings.DATA_DIR), prefix=".doctor-", delete=True):
            pass
        add("data-dir", True, str(settings.DATA_DIR))
    except OSError as exc:
        add("data-dir", False, str(exc), "Fix ownership/permissions of ETHOS_DATA_DIR")

    # JWT secret
    from backend.config import DEFAULT_JWT_SECRET

    secure = settings.JWT_SECRET != DEFAULT_JWT_SECRET
    add(
        "jwt-secret",
        secure,
        "default" if not secure else "custom",
        "Set ETHOS_JWT_SECRET via systemctl edit ethos-nas",
        required=False,
    )

    # External tools
    for tool, why, required in [
        ("ffmpeg", "thumbnails, transcodes, surveillance", True),
        ("rsync", "backup schedules", False),
        ("testparm", "Samba share validation", False),
        ("smartctl", "SMART health", False),
        ("docker", "container app", False),
        ("git", "code editor SCM", False),
    ]:
        path = shutil.which(tool)
        add(f"tool:{tool}", bool(path), path or "not found", f"Install {tool} ({why})", required=required)

    # Docker Engine + Compose v2 (Docker Manager app / Packages stacks)
    from backend.services import docker_host

    try:
        engine = docker_host.engine_status()
    except Exception:
        logger.error("Docker engine probe failed", exc_info=True)
        engine = {}
    add(
        "docker-engine",
        bool(engine.get("daemon")),
        (f"v{engine['version']}" if engine.get("version") else "not reachable"),
        "Open Docker Manager and install Docker Engine",
        required=False,
    )
    add(
        "docker-compose",
        bool(engine.get("compose")),
        engine.get("compose") or "not found",
        "Install the Docker Compose v2 plugin (Docker Manager)",
        required=False,
    )
    add(
        "docker-group",
        bool(engine.get("group_member")),
        "member" if engine.get("group_member") else "not a member",
        "Re-run setup_scripts/setup_service.sh and restart EthOS to join the docker group",
        required=False,
    )

    # OS package update helper (Settings → System). Optional: an install that
    # never re-ran setup_service.sh simply cannot install Ubuntu updates yet.
    from backend.services import os_update_service

    add(
        "os-update-helper",
        os_update_service.helper_available(),
        settings.OS_UPDATE_HELPER,
        "Run: sudo bash setup_scripts/setup_service.sh (installs the OS update helper and its two sudoers rules)",
        required=False,
    )

    # Root account helper freshness (audit #65 F3): a stale ethos-user-accounts
    # that lacks list_groups breaks Users/Groups with silent 500s.
    from backend.services import user_accounts

    probe = user_accounts.helper_readiness()
    add(
        "user-accounts-helper",
        bool(probe.get("ok")),
        str(probe.get("detail") or ""),
        "Run: sudo bash setup_scripts/setup_service.sh (reinstalls the current "
        "ethos-user-accounts helper and its sudoers rule)",
        required=False,
    )
    # Privileged configuration applied from the signed release (deploy/ethos-provision).
    import json as _json

    try:
        provision = _json.loads((settings.DATA_DIR / "provision" / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        provision = {}
    provision_status = str(provision.get("status") or "not run")
    add(
        "system-provisioning",
        provision_status in ("ok", "noop"),
        f"{provision_status} {provision.get('at') or ''}".strip(),
        "Run: sudo bash setup_scripts/setup_service.sh once — core updates apply "
        "the signed configuration automatically afterwards",
        required=False,
    )

    # The updater installs root helpers from the checkout. The backend must not
    # be able to modify it, or the service could plant its own root helper.
    deploy_dir = Path(INSTALL_DIR) / "deploy"
    try:
        writable = os.access(deploy_dir, os.W_OK)
    except OSError:
        logger.debug("os.access failed for deploy_dir", exc_info=True)
        writable = False
    add(
        "checkout-writable",
        not writable,
        str(deploy_dir),
        "Remove the service user from the repository owner's group "
        "(sudo gpasswd -d <service-user> <owner-group>): a writable checkout lets "
        "the backend plant root helpers",
        required=False,
    )

    # User store reachable
    try:
        from backend.services import users_store

        users = users_store.load()
        add("user-store", True, f"{len(users)} account(s) — {users_store.path()}")
    except Exception as exc:
        add("user-store", False, str(exc), "Check DATA_DIR permissions and users.json")

    # Store schema versions (TODO.md P5-05)
    try:
        from backend.services import json_store

        report = json_store.store_registry_report()
        versioned = [e for e in report if e["version"] is not None]
        add(
            "store-versions",
            True,
            f"{len(report)} store(s) registered, {len(versioned)} schema-versioned",
            "Add `version=`/`migrate=` when a store's shape changes",
        )
    except Exception as exc:
        add("store-versions", False, str(exc), "json_store registry unavailable", required=False)

    # Listening socket
    listening = port_is_listening(settings.PORT)
    add("listening", listening, f"port {settings.PORT}", required=False)

    required_ok = all(c["ok"] for c in checks if c["required"])
    return {"ok": required_ok, "checks": checks}


@router.get("/config-export", dependencies=[Depends(require_admin)])
async def config_export() -> Response:
    """Download the whole NAS state as a zip (admin only — contains API keys)."""
    from datetime import datetime, timezone

    from backend.services import config_archive

    try:
        payload = await asyncio.to_thread(config_archive.export_bytes)
    except OSError:
        logger.error("Config export failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not read the data directory")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="ethos-config-{stamp}.zip"'},
    )


@router.post("/config-import", dependencies=[Depends(require_admin)])
async def config_import(file: UploadFile = File(...)) -> dict:
    """Restore stores from a `config-export` archive (admin only, snapshots first)."""
    from backend.services import config_archive

    raw = await file.read()
    try:
        return await asyncio.to_thread(config_archive.import_bytes, raw)
    except config_archive.ArchiveError as exc:
        logger.warning("Config import rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError:
        logger.error("Config import failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not write the data directory")


@router.get("/config-bundle/export", dependencies=[Depends(require_admin)])
async def config_bundle_export(include_secrets: bool = False) -> Response:
    """Download disaster recovery bundle (signed, secrets excluded by default)."""
    from datetime import datetime, timezone
    from backend.services import config_bundle

    try:
        payload = await asyncio.to_thread(config_bundle.export_bundle, bool(include_secrets))
    except Exception:
        logger.error("Config bundle export failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not create bundle")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="ethos-config-bundle-{stamp}.zip"'},
    )


@router.post("/config-bundle/import-dry-run", dependencies=[Depends(require_admin)])
async def config_bundle_import_dry_run(file: UploadFile = File(...)) -> dict:
    """Dry-run import of a signed bundle: verify signature and report conflicts."""
    from backend.services import config_bundle

    raw = await file.read()
    try:
        result = await asyncio.to_thread(config_bundle.import_dry_run, raw)
    except config_bundle.BundleError as exc:
        logger.warning("Config bundle dry-run rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.error("Config bundle dry-run failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not validate bundle")
    return result


@router.post("/config-bundle/import", dependencies=[Depends(require_admin)])
async def config_bundle_import(file: UploadFile = File(...)) -> dict:
    """Import and apply a signed disaster recovery bundle."""
    from backend.services import config_bundle

    raw = await file.read()
    try:
        result = await asyncio.to_thread(config_bundle.import_bundle, raw)
    except config_bundle.BundleError as exc:
        logger.warning("Config bundle import rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError:
        logger.error("Config bundle import failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not write the data directory")
    return result


@router.get("/config-snapshots", dependencies=[Depends(require_admin)])
async def config_snapshots() -> dict:
    """List the daily state archives kept in `<DATA_DIR>/snapshots/`."""
    from backend.services import config_archive

    items = await asyncio.to_thread(config_archive.list_snapshots)
    return {
        "snapshots": items,
        "count": len(items),
        "enabled": settings.CONFIG_SNAPSHOT_ENABLED,
        "keep": settings.CONFIG_SNAPSHOT_KEEP,
        "interval": settings.CONFIG_SNAPSHOT_INTERVAL,
    }


@router.post("/config-snapshots", dependencies=[Depends(require_admin)])
async def config_snapshot_now() -> dict:
    """Take a state archive immediately (normally done daily by the sweeper)."""
    from backend.services import config_archive

    path = await asyncio.to_thread(config_archive.take_snapshot, "manual")
    if path is None:
        raise HTTPException(status_code=503, detail="Snapshot disabled or failed — see App Events")
    return {"ok": True, "name": path.name, "bytes": path.stat().st_size}


@router.get("/version")
async def app_version() -> dict:
    """Build identity for the running server."""
    return await asyncio.to_thread(_version_info)


@router.get("/doctor")
async def doctor() -> dict:
    """Environment self-check (missing tools, permissions, insecure defaults)."""
    return await asyncio.to_thread(_doctor_checks)


@router.get("/storage-usage")
async def storage_usage() -> dict:
    """Bytes/files per managed cache area (see services/retention_service.py)."""
    from backend.services.retention_service import usage

    return await asyncio.to_thread(usage)


class RetentionSweepRequest(BaseModel):
    """Optional body for POST /retention/sweep.

    ``areas`` limits the run to the named managed caches (Disk Cleaner reclaims
    one area at a time); omitting it sweeps everything, as before.
    """

    areas: list[str] | None = Field(default=None, max_length=20)

    model_config = {"extra": "forbid"}


@router.post("/retention/sweep", dependencies=[Depends(require_admin)])
async def retention_sweep(req: RetentionSweepRequest | None = None) -> dict:
    """Run the retention policy now ("Clean now" in Settings → System).

    The sweeper already runs on a timer (`ETHOS_RETENTION_INTERVAL`); this is the
    on-demand trigger. The summary is returned *and* emitted to the Notification
    Center when something was actually freed, so the result is visible later.
    """
    from backend.services.notifications_service import emit_event
    from backend.services.retention_service import area_names, sweep

    only = None
    if req and req.areas:
        unknown = sorted(set(req.areas) - set(area_names()))
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown retention area(s): {', '.join(unknown)}",
            )
        only = req.areas

    try:
        summary = await asyncio.to_thread(sweep, only)
    except Exception as exc:
        logger.error("Manual retention sweep failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Cleanup failed: {exc}") from exc

    freed = int(summary.get("freed_bytes") or 0)
    removed = int(summary.get("removed_files") or 0)
    if removed:
        emit_event(
            "success",
            "Caches cleaned",
            f"Removed {removed} item(s), freed {freed / 1_048_576:.1f} MB",
            source="storage",
        )
    logger.info("Manual retention sweep: %d item(s), %.1f MB freed", removed, freed / 1_048_576)
    return {"ok": True, **summary}


class RetentionPolicyUpdate(BaseModel):
    """Body for PUT /retention/policy (#155).

    ``trash_retention_days`` overrides the env default for the recycle-bin age
    limit; out-of-range values are rejected by FastAPI with 422.
    """

    trash_retention_days: int = Field(ge=1, le=3650)

    model_config = {"extra": "forbid"}


@router.get("/retention/policy", dependencies=[Depends(require_admin)])
async def retention_policy_get() -> dict:
    """Effective retention policy (Settings → System, #155).

    ``trash_retention_days`` is the admin override when one is stored, else the
    env default; ``source`` says which is active.
    """
    from backend.services.retention_service import get_policy

    return await asyncio.to_thread(get_policy)


@router.put("/retention/policy", dependencies=[Depends(require_admin)])
async def retention_policy_put(body: RetentionPolicyUpdate) -> dict:
    """Persist the trash age limit (days) and return the effective policy."""
    from backend.services.retention_service import set_trash_retention_days

    try:
        policy = await asyncio.to_thread(set_trash_retention_days, body.trash_retention_days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("Retention policy updated via UI: trash retention %d day(s)", body.trash_retention_days)
    return {"ok": True, **policy}


@router.post("/deps/{requirement}/install", dependencies=[Depends(require_admin)])
async def install_host_dependency(requirement: str) -> dict:
    """Install one allowlisted host requirement (e.g. archive-tools).

    The File Manager offers this when an archive needs an extractor that is not
    installed yet. Only ids from services/system_deps.py qualify, and only
    through the root-owned `ethos-system-deps` helper — never apt directly.
    """
    from backend.services import system_deps
    from backend.services.package_schema import PackageError

    meta = system_deps.SYSTEM_REQUIREMENTS.get(requirement)
    if not meta or not meta.get("serviceable"):
        raise HTTPException(status_code=400, detail=f"{requirement} cannot be installed by EthOS")
    if requirement == "docker":
        # Docker has its own fingerprinted helper and daemon checks.
        raise HTTPException(status_code=400, detail="Install Docker from the Docker Manager")

    try:
        await asyncio.to_thread(system_deps.install, requirement, None)
    except PackageError as exc:
        logger.error("Host dependency install failed (%s): %s", requirement, exc)
        raise HTTPException(status_code=exc.status or 500, detail=exc.detail) from exc
    except Exception as exc:
        logger.error("Host dependency install failed (%s)", requirement, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Install failed: {exc}") from exc

    probe = await asyncio.to_thread(system_deps.probe_one, requirement)
    logger.info("Host dependency %s installed through the API", requirement)
    return {"ok": True, **probe}


@router.post("/restart", dependencies=[Depends(require_admin)])
async def system_restart(background_tasks: BackgroundTasks) -> dict:
    """Gracefully restart the uvicorn process.

    - Daemon mode (``python -m uvicorn ...``): re-exec in place via os.execv, PID preserved.
    - Dev mode (``--reload``): trigger uvicorn's native reload of this worker.
    The response is sent first; the actual restart happens afterwards.
    """
    logger.info("Application restart requested — will restart after response is sent")
    background_tasks.add_task(_perform_restart)
    return {
        "status": "restarting",
        "message": "Restarting application. The page will reload.",
    }


@router.post("/shutdown", dependencies=[Depends(require_admin)])
async def system_shutdown(req: _LifecycleRequest) -> dict:
    """Reboot or shutdown the server via sudo systemctl."""
    if not req.confirm:
        raise HTTPException(status_code=400, detail="Must set confirm=true to proceed")

    target = req.action.lower() if req.action else "reboot"
    if target not in ("reboot", "shutdown"):
        raise HTTPException(status_code=400, detail=f"Unknown action: {target}")

    logger.warning("Server %s requested by admin — sudo systemctl %s", target, target)
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["sudo", "-n", "systemctl", target],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return {"ok": True, "status": "success", "action": target, "message": f"Server will {target}"}
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="sudo or systemctl not available on this system")
    except subprocess.TimeoutExpired:
        logger.error("systemctl %s timed out", target)
        return {"ok": True, "status": "success", "action": target, "message": f"Server will {target}"}


# ── User preferences (i18n) ────────────────────────────────────────────────

LOCALES_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "static" / "locales"
_DEFAULT_LOCALE = "en"


def _user_prefs_path(username: str) -> Path:
    return settings.DATA_DIR / "user-preferences" / f"{username}.json"


def _locale_index() -> dict:
    """Read locales/index.json (single source of truth); return safe defaults."""
    index_path = LOCALES_DIR / "index.json"
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        locales = [
            {
                "code": str(item.get("code") or "").strip(),
                "label": str(item.get("label") or item.get("code") or "").strip(),
                "dir": "rtl" if item.get("dir") == "rtl" else "ltr",
            }
            for item in (data.get("locales") or [])
            if isinstance(item, dict) and str(item.get("code") or "").strip()
        ]
        default = str(data.get("default") or "").strip() or _DEFAULT_LOCALE
        if not locales:
            raise ValueError("index.json has no locales")
        codes = [item["code"] for item in locales]
        if default not in codes:
            default = codes[0]
        return {"default": default, "locales": locales}
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Could not read locale index %s: %s", index_path, exc)
        # Legacy fallback: locale catalogs without an index (never treat index as a locale).
        try:
            codes = sorted(
                p.stem for p in LOCALES_DIR.glob("*.json") if p.name != "index.json"
            )
        except OSError:
            codes = []
        if not codes:
            codes = [_DEFAULT_LOCALE]
        locales = [{"code": code, "label": code, "dir": "ltr"} for code in codes]
        return {"default": _DEFAULT_LOCALE if _DEFAULT_LOCALE in codes else codes[0], "locales": locales}


def _allowed_locales() -> list[str]:
    return [item["code"] for item in _locale_index()["locales"]]


def _default_locale() -> str:
    return _locale_index()["default"]


class _UserPreferencesUpdate(BaseModel):
    locale: str


@router.get("/user-preferences")
async def get_user_preferences(request: Request) -> dict:
    user = getattr(request.state, "current_user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    username = str(user.get("username") or "")
    if not username:
        raise HTTPException(status_code=400, detail="User not identified")
    path = _user_prefs_path(username)
    index = _locale_index()
    store = json_store.get(path, dict)
    data = store.load()
    locale = data.get("locale") or index["default"]
    if locale not in _allowed_locales():
        locale = index["default"]
    return {"locale": locale, "locales": index["locales"]}


@router.post("/user-preferences")
async def update_user_preferences(request: Request, body: _UserPreferencesUpdate) -> dict:
    user = getattr(request.state, "current_user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    username = str(user.get("username") or "")
    if not username:
        raise HTTPException(status_code=400, detail="User not identified")
    locale = body.locale.strip()
    index = _locale_index()
    allowed = [item["code"] for item in index["locales"]]
    if locale not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported locale '{locale}'. Allowed: {', '.join(allowed)}")
    path = _user_prefs_path(username)
    # Ensure directory exists
    path.parent.mkdir(parents=True, exist_ok=True)
    store = json_store.get(path, dict)

    # Update atomically (mutate in place as json_store.update expects)
    def _mutator(d):
        if not isinstance(d, dict):
            d = {}
        d["locale"] = locale
        return d

    store.update(_mutator)
    logger.info("User %s locale updated to %s", username, locale)
    return {"locale": locale, "locales": index["locales"]}


@router.put("/user-preferences")
async def put_user_preferences(request: Request, body: _UserPreferencesUpdate) -> dict:
    # Alias for POST to match frontend expectations / issue description
    return await update_user_preferences(request, body)
