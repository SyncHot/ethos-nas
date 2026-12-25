"""Supervisor for ``runtime: venv`` packages.

A venv package owns a private virtualenv at ``<package>/venv`` and one loopback
process. This module builds the venv from the package's offline wheelhouse,
starts the entry point as the service user, pipes stdout/stderr into the unified
log store as ``pkg:<id>``, health-probes the declared port and restarts the
process a bounded number of times.

Nothing here imports the package's code into the core interpreter: the core
process only speaks HTTP to ``127.0.0.1:<ui.port>``. That is what keeps heavy
dependencies (opencv, yt-dlp, …) out of ``.venv`` — see docs/app-store.md.
"""

import asyncio
import logging
import os
import re
import shutil
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from backend.config import settings
from backend.services import child_limits, json_store, log_service, package_ports, packages_store, shutdown_state
from backend.services.package_schema import PackageError
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.package_runtime")

VENV_DIRNAME = "venv"
BUILD_TIMEOUT = 900  # venv + offline pip install
STOP_TIMEOUT = 8  # SIGTERM grace before SIGKILL
HEALTH_TIMEOUT = 45  # cold start on a Raspberry Pi is slow
RESTART_LIMIT = 3
RESTART_WINDOW = 600  # seconds; the counter resets after this
LIVENESS_INTERVAL_SECONDS = 60  # probe cadence for running venv services (#456)
LIVENESS_FAIL_LIMIT = 3  # consecutive probe failures before event + restart
LIVENESS_RESTART_COOLDOWN = 120  # min seconds between two liveness restarts
LOG_MAX = 2000

# uvicorn/werkzeug-style access log line: `127.0.0.1 "GET /health HTTP/1.1" 200 -`
_HTTP_ACCESS_RE = re.compile(r'"(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)\s+\S+(?:\s+HTTP/[\d.]+)?"\s+(\d{3})')
_ERROR_TOKENS = ("ERROR", "CRITICAL", "FATAL", "TRACEBACK (MOST RECENT CALL LAST)")
_WARN_TOKENS = ("WARNING", "WARN")


@dataclass
class _Handle:
    package_id: str
    process: asyncio.subprocess.Process
    port: int
    readers: list[asyncio.Task] = field(default_factory=list)
    supervisor: Optional[asyncio.Task] = None
    stopping: bool = False


_HANDLES: dict[str, _Handle] = {}


# ── Paths ───────────────────────────────────────────────────────────────────


def venv_dir(package_dir: Path) -> Path:
    return Path(package_dir) / VENV_DIRNAME


def venv_python(package_dir: Path) -> Path:
    return venv_dir(package_dir) / "bin" / "python"


def data_dir(pkg_id: str) -> Path:
    return packages_store.PACKAGES_ROOT / "data" / pkg_id


def _runtime_record(pkg_id: str) -> dict:
    record = packages_store.get_package(pkg_id)
    if not record:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    if str(record.get("runtime") or "compose") != "venv":
        raise PackageError(f"Package {pkg_id!r} is not a runtime 'venv' package", 400)
    return record


def _service_port(record: dict) -> int:
    python_cfg = record.get("python") or {}
    port = int(python_cfg.get("port") or ((record.get("ui") or {}).get("port") or 0))
    if not 1 <= port <= 65535:
        raise PackageError("runtime 'venv' package has no usable service port", 500)
    return port


# ── Stale process tracking ──────────────────────────────────────────────────
#
# A restart through `/api/system/restart` finishes with `os.execv`, which keeps
# the PID and never runs the ASGI lifespan shutdown. Package services started by
# the previous image therefore stay alive as children of the same process, while
# the new image has no `_Handle` for them — autostart then fails with “port
# already in use” and Stop/Uninstall cannot reach them. A pidfile written at
# start (plus the `ETHOS_PACKAGE_ID` env marker) lets the next image stop them.


def _run_dir() -> Path:
    return packages_store.PACKAGES_ROOT / "run"


def _pid_file(pkg_id: str) -> Path:
    return _run_dir() / f"{pkg_id}.pid"


def _write_pidfile(pkg_id: str, pid: int) -> None:
    try:
        _run_dir().mkdir(parents=True, exist_ok=True)
        _pid_file(pkg_id).write_text(str(pid), encoding="utf-8")
    except OSError:
        logger.warning("Could not write the runtime pidfile for %s", pkg_id, exc_info=True)


def _clear_pidfile(pkg_id: str) -> None:
    try:
        _pid_file(pkg_id).unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove the runtime pidfile for %s", pkg_id, exc_info=True)


def _read_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


def _pid_running(pid: int) -> bool:
    """True when the PID exists and is not a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    parts = stat.rsplit(")", 1)
    if len(parts) != 2:
        return False
    return parts[1].split()[0] != "Z"


def _is_package_process(pid: int, pkg_id: str, package_dir: Path) -> bool:
    """Identify one of our package services without trusting the PID alone."""
    cmdline = _read_cmdline(pid)
    if not cmdline or str(package_dir) not in cmdline:
        return False
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        # The cmdline already points inside this package directory.
        return True
    return f"ETHOS_PACKAGE_ID={pkg_id}".encode() in environ


def _find_package_processes(pkg_id: str, package_dir: Path) -> list[int]:
    """PIDs running this package (including orphans reparented to init)."""
    found: list[int] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return found
    me = os.getpid()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        if _is_package_process(pid, pkg_id, package_dir):
            found.append(pid)
    return found


def cleanup_stale(pkg_id: str) -> bool:
    """Stop a package process left behind by an in-place restart.

    Prefers the pidfile, then falls back to a `/proc` scan marked with
    `ETHOS_PACKAGE_ID` — the latter also covers orphans reparented to init after
    a hard crash. Returns True when at least one process was signalled.
    """
    package_dir = packages_store.package_dir(pkg_id)
    pids: list[int] = []
    try:
        raw = _pid_file(pkg_id).read_text(encoding="utf-8").strip()
    except OSError:
        raw = ""
    if raw:
        try:
            pid = int(raw)
        except ValueError:
            pid = 0
        if pid > 1 and _pid_running(pid) and _is_package_process(pid, pkg_id, package_dir):
            pids = [pid]

    if not pids:
        pids = _find_package_processes(pkg_id, package_dir)

    if not pids:
        _clear_pidfile(pkg_id)
        return False

    for pid in pids:
        logger.warning("Stopping stale package process %s (pid %s) left by an in-place restart", pkg_id, pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except OSError as exc:
            logger.error("Could not signal stale pid %s for %s: %s", pid, pkg_id, exc)
            continue

        deadline = time.monotonic() + STOP_TIMEOUT
        while time.monotonic() < deadline and _pid_running(pid):
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, OSError):
                # Harmless: the PID may not be our child (reparented after a
                # hard restart) or may already have been reaped.
                pass
            time.sleep(0.1)
        if _pid_running(pid):
            logger.warning("Package %s ignored SIGTERM; killing pid %s", pkg_id, pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                # Harmless: the process exited between the check and the kill.
                pass
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, OSError):
                # Harmless: nothing left to reap for this PID.
                pass

    _clear_pidfile(pkg_id)
    return True


# ── Process helpers ─────────────────────────────────────────────────────────


def _base_env(pkg_id: str, package_dir: Path, port: int) -> dict:
    state = data_dir(pkg_id)
    (state / "tmp").mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "HOME": str(state),
        "TMPDIR": str(state / "tmp"),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "ETHOS_PACKAGE_ID": pkg_id,
        "ETHOS_PACKAGE_PORT": str(port),
        "ETHOS_PACKAGE_DIR": str(package_dir),
        "ETHOS_PACKAGE_DATA_DIR": str(state),
        # Read-only hint for one-time migrations out of the core data dir (a
        # package runs as the same user, so this grants no new access).
        "ETHOS_CORE_DATA_DIR": str(settings.DATA_DIR),
    }


def _pip_env(pkg_id: str, package_dir: Path) -> dict:
    env = _base_env(pkg_id, package_dir, 0)
    # No user/system pip configuration, no index, no network fallback.
    env.update(
        {
            "PIP_CONFIG_FILE": os.devnull,
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
        }
    )
    return env


async def _run(cmd: list[str], *, cwd: Path, env: dict, timeout: int, what: str) -> tuple[int, str]:
    """Run a command with an argument list (never shell) and a hard timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError as exc:
        raise PackageError(f"{what} failed: executable not found ({exc})", 500) from exc
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        proc.kill()
        # Reap the child so a timed-out process does not linger as a zombie
        # until GC (same pattern as video_engine._run).
        await proc.wait()
        logger.error("%s timed out after %ss for %s", what, timeout, cwd)
        raise PackageError(f"{what} timed out after {timeout}s", 504) from None
    text = stdout.decode(errors="replace") if stdout else ""
    return proc.returncode or 0, text


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def plan_service_port(pkg_id: str, record: dict, *, previous: Optional[dict] = None) -> tuple[int, Optional[dict]]:
    """Effective service port for a venv package — re-map a busy one (#375).

    Mirrors the compose ``_port_plan`` behaviour for ``runtime: venv``: when the
    declared port is taken (another package's remap, a dev server, …) the
    service moves to a free port nearby instead of failing the install/update
    with "Port N is already in use". The previous remap target is sticky while
    it stays free, ports reserved by other installed packages are skipped, and
    only an exhausted range raises 409. Returns ``(port, port_remap)``;
    ``port_remap`` is ``None`` when the declared port could be used unchanged.
    """
    declared = _service_port(record)
    reserved = package_ports.reserved_ports(pkg_id)
    try:
        keep = int((previous or {}).get("to") or 0)
    except (TypeError, ValueError):
        keep = 0
    if keep and keep != declared and keep not in reserved and package_ports.port_free(keep):
        # Sticky: the URL the user already opened keeps working across updates.
        new_port = keep
    elif not package_ports.port_free(declared) or declared in reserved:
        try:
            new_port = package_ports.allocate_port(declared, reserved=reserved | {declared})
        except ValueError:
            owner = package_ports.port_owner(declared)
            where = f" by {owner}" if owner else ""
            raise PackageError(
                f"Port {declared} is already used{where} and no free port was found nearby. "
                f"Free the port or stop that service first.",
                409,
            ) from None
    else:
        return declared, None
    if new_port == declared:
        return declared, None
    owner = package_ports.port_owner(declared)
    logger.info(
        "Package %s: service port %d is in use%s — starting on %d instead",
        pkg_id,
        declared,
        f" by {owner}" if owner else "",
        new_port,
    )
    return new_port, {"from": declared, "to": new_port, "reserved": [new_port]}


def _probe(port: int, path: str) -> bool:
    url = f"http://127.0.0.1:{port}{path if path.startswith('/') else '/' + path}"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except Exception:
        return False


# ── venv build ──────────────────────────────────────────────────────────────


async def build(package_dir: Path, record: dict, job_id: str) -> None:
    """Create the private venv and install the wheelhouse, fully offline."""
    from backend.services import package_jobs, package_wheels

    pkg_id = str(record.get("id") or "")
    python_cfg = record.get("python") or {}
    requirements = list(python_cfg.get("requirements") or [])

    required_python = str(python_cfg.get("requires_python") or "").strip()
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    if required_python and required_python != running:
        raise PackageError(
            f"Package needs Python {required_python}; this core runs {running}",
            409,
        )

    wheelhouse = Path(package_dir) / package_wheels.WHEELHOUSE_DIRNAME
    wheels = sorted(wheelhouse.glob("*.whl")) if wheelhouse.is_dir() else []
    if not requirements:
        # Stdlib-only service: the venv exists for isolation from the core
        # interpreter, but there is nothing to install.
        package_jobs.log(job_id, "stdlib-only package environment (no dependencies)")
    elif not wheels:
        raise PackageError("Wheelhouse is missing from the package payload; reinstall the package", 500)
    else:
        package_jobs.log(job_id, f"building private venv from {len(wheels)} wheel(s)")

    target = venv_dir(package_dir)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    rc, output = await _run(
        [sys.executable, "-m", "venv", str(target)],
        cwd=Path(package_dir),
        env=_base_env(pkg_id, Path(package_dir), 0),
        timeout=300,
        what="venv creation",
    )
    if rc != 0:
        logger.error("venv creation failed for %s: %s", pkg_id, output[-400:])
        raise PackageError(f"Could not create the package venv: {output.strip()[-300:]}", 500)

    if not requirements:
        logger.info("Built empty venv for %s (stdlib-only service)", pkg_id)
        return

    command = [
        str(venv_python(package_dir)),
        "-m",
        "pip",
        "install",
        "--no-index",
        f"--find-links={wheelhouse}",
        "--only-binary",
        ":all:",
        "--no-input",
        "--no-cache-dir",
        "--disable-pip-version-check",
        *requirements,
    ]
    rc, output = await _run(
        command,
        cwd=Path(package_dir),
        env=_pip_env(pkg_id, Path(package_dir)),
        timeout=BUILD_TIMEOUT,
        what="offline pip install",
    )
    tail = " | ".join(line for line in output.strip().splitlines()[-3:])
    if rc != 0:
        logger.error("pip install failed for %s (rc=%s): %s", pkg_id, rc, tail)
        raise PackageError(f"Offline dependency install failed: {tail[-300:]}", 500)
    package_jobs.log(job_id, f"dependencies installed: {', '.join(requirements)[:180]}")
    logger.info("Built venv for %s (%d requirement(s))", pkg_id, len(requirements))


# ── Lifecycle ───────────────────────────────────────────────────────────────


def is_running(pkg_id: str) -> bool:
    handle = _HANDLES.get(pkg_id)
    return bool(handle and handle.process.returncode is None)


def status(pkg_id: str) -> str:
    return "running" if is_running(pkg_id) else "stopped"


def classify_pipe_level(text: str) -> str:
    """Classify one package stdout/stderr line before it hits the log store.

    Many services (uvicorn/werkzeug, …) write routine access logs to stderr;
    recording every stderr line as ``warning`` flooded the Log Viewer with
    ``200``/healthcheck noise and buried genuine failures (#391). Rules:

    * HTTP access lines are classified by status: 5xx → ``error``,
      4xx → ``warning``, 2xx/3xx (incl. health probes) → ``info``;
    * ERROR/CRITICAL/FATAL/Traceback markers → ``error``;
    * WARNING/WARN markers → ``warning``;
    * anything else → ``info`` (routine stderr no longer counts as warning).
    """
    match = _HTTP_ACCESS_RE.search(text)
    if match:
        status = int(match.group(1))
        if status >= 500:
            return "error"
        if status >= 400:
            return "warning"
        return "info"
    upper = text.upper()
    if any(token in upper for token in _ERROR_TOKENS):
        return "error"
    if any(token in upper for token in _WARN_TOKENS):
        return "warning"
    return "info"


async def _pipe(pkg_id: str, stream: asyncio.StreamReader) -> None:
    while True:
        line = await stream.readline()
        if not line:
            return
        text = line.decode(errors="replace").strip()
        if text:
            log_service.record(classify_pipe_level(text), "package-runtime", text[:LOG_MAX], app=f"pkg:{pkg_id}")


async def _wait_healthy(pkg_id: str, port: int, path: str, process: asyncio.subprocess.Process) -> None:
    deadline = time.time() + HEALTH_TIMEOUT
    while time.time() < deadline:
        if process.returncode is not None:
            raise PackageError(f"Service exited during startup (code {process.returncode})", 502)
        if await asyncio.to_thread(_probe, port, path):
            return
        await asyncio.sleep(1.0)
    raise PackageError(f"Service did not become healthy on 127.0.0.1:{port} within {HEALTH_TIMEOUT}s", 504)


async def _supervise(pkg_id: str) -> None:
    """Restart the service when it exits unexpectedly (bounded, rate-limited)."""
    restarts = 0
    window_start = time.time()
    while True:
        handle = _HANDLES.get(pkg_id)
        if not handle:
            return
        returncode = await handle.process.wait()
        for reader in handle.readers:
            reader.cancel()
        if handle.stopping or _HANDLES.get(pkg_id) is not handle:
            return
        if shutdown_state.is_set():
            # SIGTERM/teardown killed the child on purpose — restarting it here
            # would resurrect a process the unit stop is about to SIGKILL.
            logger.info("%s: service exited during shutdown — not restarting", pkg_id)
            return
        _HANDLES.pop(pkg_id, None)
        _clear_pidfile(pkg_id)

        now = time.time()
        if now - window_start > RESTART_WINDOW:
            restarts, window_start = 0, now
        restarts += 1
        record = packages_store.get_package(pkg_id)
        name = str((record or {}).get("name") or pkg_id)
        if restarts > RESTART_LIMIT:
            message = f"Service exited with code {returncode}; giving up after {RESTART_LIMIT} restarts"
            logger.error("%s: %s", pkg_id, message)
            log_service.record("error", "package-runtime", message, app=f"pkg:{pkg_id}")
            emit_event(
                "error", f"Package {name} is not running", message, source="packages", dedupe_key=f"pkg-crash:{pkg_id}"
            )
            return

        logger.warning("%s: service exited (code %s), restart %d/%d", pkg_id, returncode, restarts, RESTART_LIMIT)
        log_service.record(
            "warning",
            "package-runtime",
            f"Service exited (code {returncode}); restarting ({restarts}/{RESTART_LIMIT})",
            app=f"pkg:{pkg_id}",
        )
        await asyncio.sleep(2)
        if not record:
            return
        try:
            await start(pkg_id, record, supervise=False)
        except PackageError as exc:
            logger.error("Restart failed for %s: %s", pkg_id, exc.detail)
            emit_event(
                "error",
                f"Package {name} is not running",
                exc.detail,
                source="packages",
                dedupe_key=f"pkg-crash:{pkg_id}",
            )
            return


# ── Liveness probe for running services (#456) ──────────────────────────────
#
# `_supervise` only reacts to a process *exit*; a venv service that is alive but
# wedged (health port not answering — e.g. a deadlocked extractor) keeps the UI
# dead until somebody restarts it by hand. This loop reuses `_probe` on every
# running handle; after LIVENESS_FAIL_LIMIT consecutive failures it publishes one
# Notification Center event (the `dedupe_key` collapses repeats) and restarts the
# service, bounded and rate-limited like `_supervise`. Per-package failure and
# restart state lives in a versioned json_store, so a core restart neither
# re-alerts nor restart-storms a condition already seen.


def _liveness_migrate(old_version: int, new_version: int, data):
    # v1 is the first schema; normalize anything unreadable to an empty state.
    return data if isinstance(data, dict) else {}


_LIVENESS_STORE = json_store.get(
    settings.DATA_DIR / "packages" / "venv-liveness.json",
    dict,
    version=1,
    migrate=_liveness_migrate,
)


def _load_liveness() -> dict:
    try:
        data = _LIVENESS_STORE.load()
    except Exception:
        logger.error("Cannot read the venv liveness store", exc_info=True)
        return {}
    services = data.get("services") if isinstance(data, dict) else None
    return services if isinstance(services, dict) else {}


def _save_liveness(services: dict) -> None:
    # Bounded like the compose health state: a NAS runs a handful of packages.
    items = list(services.items())[:200]

    def _apply(data) -> None:
        if not isinstance(data, dict):
            raise TypeError("venv liveness store must be a JSON object")
        data["services"] = dict(items)

    try:
        _LIVENESS_STORE.update(_apply)
    except Exception:
        logger.error("Cannot save the venv liveness store", exc_info=True)


async def check_liveness_once() -> dict:
    """Probe every running venv service; act on a persistently dead port.

    Returns the liveness state after this round (tests and diagnostics read it).
    """
    if shutdown_state.is_set():
        return _load_liveness()
    state = _load_liveness()
    changed = False
    for pkg_id, handle in list(_HANDLES.items()):
        if handle.stopping or handle.process.returncode is not None:
            continue
        record = packages_store.get_package(pkg_id)
        if not record:
            continue
        name = str(record.get("name") or pkg_id)
        health = record.get("healthcheck") or {}
        path = str(health.get("path") or "/")
        try:
            ok = await asyncio.to_thread(_probe, handle.port, path)
        except Exception:
            logger.error("Liveness probe errored for %s", pkg_id, exc_info=True)
            ok = False
        entry = dict(state.get(pkg_id) or {})
        if ok:
            if entry.get("failures"):
                entry["failures"] = 0
                changed = True
                logger.info("%s: liveness probe recovered", pkg_id)
            state[pkg_id] = entry
            continue
        changed = True
        entry["failures"] = int(entry.get("failures") or 0) + 1
        state[pkg_id] = entry
        if entry["failures"] < LIVENESS_FAIL_LIMIT:
            continue
        # Threshold reached: one deduped event, then a bounded restart.
        now = time.time()
        window_start = float(entry.get("window_start") or 0)
        if now - window_start > RESTART_WINDOW:
            restarts, window_start = 1, now
        else:
            restarts = int(entry.get("restarts") or 0) + 1
        entry["restarts"] = restarts
        entry["window_start"] = window_start
        entry["failures"] = 0
        message = f"Health probe failed {LIVENESS_FAIL_LIMIT} times in a row on 127.0.0.1:{handle.port}{path}"
        logger.error("%s: %s", pkg_id, message)
        log_service.record("error", "package-runtime", message, app=f"pkg:{pkg_id}")
        emit_event(
            "error",
            f"Package {name} is unresponsive",
            message,
            source="packages",
            dedupe_key=f"pkg-unhealthy:{pkg_id}",
            action={"label": "Open Packages", "appId": "packages"},
        )
        if restarts > RESTART_LIMIT:
            logger.error(
                "%s: giving up after %d liveness restarts in %ss",
                pkg_id,
                RESTART_LIMIT,
                RESTART_WINDOW,
            )
            continue
        if now - float(entry.get("last_restart") or 0) < LIVENESS_RESTART_COOLDOWN:
            logger.info("%s: liveness restart skipped (cooldown)", pkg_id)
            continue
        entry["last_restart"] = now
        try:
            await restart(pkg_id)
            logger.warning("%s: restarted after %d failed liveness probes", pkg_id, LIVENESS_FAIL_LIMIT)
        except PackageError as exc:
            logger.error("Liveness restart failed for %s: %s", pkg_id, exc.detail)
            emit_event(
                "error",
                f"Package {name} is unresponsive",
                exc.detail,
                source="packages",
                dedupe_key=f"pkg-unhealthy:{pkg_id}",
            )
    # Only running services matter; forget the rest so the file stays small.
    state = {pkg_id: entry for pkg_id, entry in state.items() if pkg_id in _HANDLES}
    if changed:
        _save_liveness(state)
    return state


_liveness_task: Optional[asyncio.Task] = None
_liveness_stop: Optional[asyncio.Event] = None


async def _liveness_loop(stop: asyncio.Event) -> None:
    logger.info("Package venv liveness monitor started (every %ss)", LIVENESS_INTERVAL_SECONDS)
    while not stop.is_set():
        # Sleep first: a short-lived dev/test instance must not probe anything.
        try:
            await asyncio.wait_for(stop.wait(), timeout=LIVENESS_INTERVAL_SECONDS)
            break
        except asyncio.TimeoutError:
            pass  # the timeout is the scheduled wake-up, not a failure
        try:
            await check_liveness_once()
        except Exception:
            logger.error("Package venv liveness iteration failed", exc_info=True)
    logger.info("Package venv liveness monitor stopped")


def start_liveness_monitor() -> None:
    global _liveness_task, _liveness_stop
    if _liveness_task is not None and not _liveness_task.done():
        return
    from backend.services.task_registry import spawn

    _liveness_stop = asyncio.Event()
    _liveness_task = spawn(_liveness_loop(_liveness_stop), name="package-venv-liveness")


async def stop_liveness_monitor() -> None:
    global _liveness_task, _liveness_stop
    if _liveness_stop is not None:
        _liveness_stop.set()
    if _liveness_task is not None and not _liveness_task.done():
        try:
            await asyncio.wait_for(_liveness_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logger.debug("Package venv liveness monitor did not stop in time", exc_info=True)
    _liveness_task = None
    _liveness_stop = None


def _service_command(record: dict, python_bin: Path, entry_path: Path) -> list[str]:
    """Build the service launch command, applying the optional memory cap.

    Audit A1 (ethos-nas#292): a package may declare ``python.memory_mb``; the
    cap then rides the same RLIMIT_AS launcher as the media children
    (``services/child_limits.py``) — no root, no systemd unit. No field means
    no cap, so existing packages keep today's behaviour.
    """
    cmd = [str(python_bin), str(entry_path)]
    memory_mb = (record.get("python") or {}).get("memory_mb")
    if memory_mb:
        # nice=0: package services are foreground, not background media work.
        cmd = child_limits.wrap(cmd, mem_mb=int(memory_mb), nice=0)
    return cmd


def _remap_busy_port(pkg_id: str, record: dict, port: int, job_id: Optional[str]) -> tuple[dict, int]:
    """Re-map a busy service port and persist the effective one (#375).

    The record keeps the new ``python.port`` (plus ``port_remap``) so the window,
    the proxy and the health probe all follow — exactly like the compose override
    does. Returns the updated record and the port to launch on.
    """
    new_port, remap = plan_service_port(pkg_id, record, previous=record.get("port_remap"))
    if not remap:
        return record, port
    record = {
        **record,
        "python": {**(record.get("python") or {}), "port": new_port},
        "port_remap": remap,
    }
    ui_cfg = record.get("ui")
    if isinstance(ui_cfg, dict) and ui_cfg.get("port"):
        record = {**record, "ui": {**ui_cfg, "port": new_port}}
    try:
        packages_store.replace_package(record)
    except PackageError:
        # The service still starts on the free port; only the persisted record
        # lags (e.g. a synthetic record that was never installed).
        logger.warning("Could not persist the remapped port for %s", pkg_id, exc_info=True)
    if job_id:
        log_service.record(
            "warning",
            "package-runtime",
            f"Port {remap['from']} is in use — service moved to 127.0.0.1:{new_port}",
            app=f"pkg:{pkg_id}",
        )
    return record, new_port


async def start(
    pkg_id: str, record: Optional[dict] = None, job_id: Optional[str] = None, *, supervise: bool = True
) -> dict:
    """Launch the package service and wait until its health endpoint answers."""
    if shutdown_state.is_set():
        raise PackageError("The server is shutting down", 503)
    record = record or _runtime_record(pkg_id)
    if is_running(pkg_id):
        return {"package": pkg_id, "status": "running", "port": _service_port(record)}

    # A process can outlive an `os.execv` restart; it would make the port check
    # below fail even though the package is ours. Stop it first.
    await asyncio.to_thread(cleanup_stale, pkg_id)

    package_dir = packages_store.package_dir(pkg_id)
    python_bin = venv_python(package_dir)
    if not python_bin.exists():
        raise PackageError("Package environment is not built; reinstall the package", 409)
    entry = (record.get("python") or {}).get("entry") or ""
    entry_path = package_dir / str(entry)
    if not entry or not entry_path.is_file():
        raise PackageError(f"python.entry is missing from the package: {entry or 'unset'}", 500)

    port = _service_port(record)
    if await asyncio.to_thread(_port_in_use, port):
        # A busy declared port is re-mapped instead of failing the start (#375).
        record, port = _remap_busy_port(pkg_id, record, port, job_id)

    process = await asyncio.create_subprocess_exec(
        *_service_command(record, python_bin, entry_path),
        cwd=str(package_dir),
        env=_base_env(pkg_id, package_dir, port),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _write_pidfile(pkg_id, process.pid)
    handle = _Handle(package_id=pkg_id, process=process, port=port)
    # We spawn with stdout/stderr=PIPE, so both streams always exist; the None
    # guard only satisfies the type checker.
    if process.stdout is not None and process.stderr is not None:
        handle.readers = [
            asyncio.create_task(_pipe(pkg_id, process.stdout), name=f"pkg-out-{pkg_id}"),
            asyncio.create_task(_pipe(pkg_id, process.stderr), name=f"pkg-err-{pkg_id}"),
        ]
    _HANDLES[pkg_id] = handle

    health = record.get("healthcheck") or {}
    path = str(health.get("path") or "/")
    try:
        await _wait_healthy(pkg_id, port, path, process)
    except PackageError:
        await stop(pkg_id)
        raise

    if supervise:
        handle.supervisor = asyncio.create_task(_supervise(pkg_id), name=f"pkg-super-{pkg_id}")
    memory_mb = (record.get("python") or {}).get("memory_mb")
    logger.info(
        "Started package service %s on 127.0.0.1:%s%s",
        pkg_id,
        port,
        f" (memory cap {memory_mb} MiB)" if memory_mb else "",
    )
    if job_id:
        log_service.record("info", "package-runtime", f"Service listening on 127.0.0.1:{port}", app=f"pkg:{pkg_id}")
    return {"package": pkg_id, "status": "running", "port": port}


async def stop(pkg_id: str) -> bool:
    """Terminate the service (SIGTERM, then SIGKILL) and drop the handle."""
    handle = _HANDLES.pop(pkg_id, None)
    if not handle:
        # No handle (e.g. autostart failed after an in-place restart): still try
        # to stop a process identified by the pidfile / env marker.
        return await asyncio.to_thread(cleanup_stale, pkg_id)
    handle.stopping = True
    process = handle.process
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            logger.debug("Package process for %s already gone", pkg_id)
        try:
            await asyncio.wait_for(process.wait(), timeout=STOP_TIMEOUT)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("Package %s ignored SIGTERM; killing it", pkg_id)
            process.kill()
            await process.wait()
    for reader in handle.readers:
        reader.cancel()
    if handle.supervisor and not handle.supervisor.done():
        handle.supervisor.cancel()
    _clear_pidfile(pkg_id)
    logger.info("Stopped package service %s", pkg_id)
    return True


async def restart(pkg_id: str) -> dict:
    record = _runtime_record(pkg_id)
    await stop(pkg_id)
    return await start(pkg_id, record)


async def shutdown_all() -> None:
    """Stop every supervised service and any stale process left by a restart."""
    # Concurrently: sequential stops wait STOP_TIMEOUT each, which can push the
    # whole teardown past systemd's TimeoutStopSec on a slow box.
    pkg_ids = list(_HANDLES)
    results = await asyncio.gather(*(stop(pkg_id) for pkg_id in pkg_ids), return_exceptions=True)
    for pkg_id, result in zip(pkg_ids, results):
        if isinstance(result, BaseException):
            logger.error("Could not stop package service %s", pkg_id, exc_info=result)
    # No handle but a live process: only possible after os.execv / a crash.
    for record in packages_store.load_installed():
        if str(record.get("runtime") or "compose") != "venv":
            continue
        pkg_id = str(record.get("id") or "")
        if not pkg_id:
            continue
        try:
            await asyncio.to_thread(cleanup_stale, pkg_id)
        except Exception:
            logger.error("Could not clean up stale package process %s", pkg_id, exc_info=True)


async def autostart_all() -> None:
    """Start installed venv packages after boot; failures become notifications."""
    for record in packages_store.load_installed():
        if str(record.get("runtime") or "compose") != "venv":
            continue
        pkg_id = str(record.get("id") or "")
        if not pkg_id or is_running(pkg_id):
            continue
        try:
            await start(pkg_id, record)
        except PackageError as exc:
            logger.error("Autostart failed for %s: %s", pkg_id, exc.detail)
            emit_event(
                "warning",
                f"Package {record.get('name') or pkg_id} did not start",
                exc.detail,
                source="packages",
                dedupe_key=f"pkg-autostart:{pkg_id}",
            )
