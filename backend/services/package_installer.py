"""Install / update / uninstall a package as a Compose service.

The install is staged first: manifests and files are downloaded and verified
into a staging directory, the compose file is linted, and only then is the
package directory swapped in. Updates keep a backup of the previous directory
and restore it if the new service fails to start.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

import yaml

from backend.config import APP_VERSION, settings
from backend.services import (
    json_store,
    package_cleanup,
    package_env,
    package_gpu,
    package_jobs,
    package_ports,
    package_preupdate,
    package_repo,
    package_runtime,
    package_state,
    package_wheels,
    packages_store,
    system_deps,
)
from backend.services.compose_policy import enforce_compose
from backend.services.notifications_service import emit_event
from backend.services.package_schema import (
    PackageError,
    check_min_ethos_version,
    check_pkg_id,
    version_gt,
)

logger = logging.getLogger("ethos-nas.services.package_installer")

# Shared budget for fast compose ops (up/down/ls). Image pulls get their own,
# longer, configurable budget — settings.PACKAGE_PULL_TIMEOUT (#52).
COMPOSE_TIMEOUT = 300

# `docker info` is slow and the root does not move while the daemon runs.
_DOCKER_ROOT_CACHE: Optional[str] = None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _discard_dir(path: Path, reason: str) -> bool:
    """Remove a package directory, falling back to moving it aside.

    A failed compose start can leave files the service user cannot delete (a
    container that ran as root may have created entries next to the read-only
    mount). Deleting then silently fails and the next install refuses with
    "Package directory already exists". Renaming only needs write access to the
    parent — which the service owns — so a retry can always proceed.

    A pure ``os.rename`` is tried first: it preserves the tree as-is and, when
    it fails, the underlying error is logged before the copy fallback (#519) —
    ``shutil.move``'s internal rename-to-copytree fallback used to swallow it,
    hiding the real cause (e.g. EBUSY while a container still bind-mounts the
    directory).
    """
    if not path.exists():
        return True
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError as exc:  # ignore_errors swallows most; exotic paths can still raise
        logger.warning("rmtree of %s raised despite ignore_errors: %s", path, exc)
    if not path.exists():
        return True
    # Unique backup name: `int(time.time())` has second resolution, and two
    # reclaims in the same second would otherwise collide (ENOTEMPTY on rename,
    # "already exists" on the copy fallback) — #519.
    stale = packages_store.BACKUP_DIR / f"{path.name}-{reason}-{int(time.time())}"
    suffix = 0
    while stale.exists():
        suffix += 1
        stale = packages_store.BACKUP_DIR / f"{path.name}-{reason}-{int(time.time())}-{suffix}"
    try:
        stale.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(path, stale)
        except OSError as exc:
            logger.warning("Could not rename %s aside (%s); falling back to copy", path, exc)
            shutil.move(str(path), str(stale))
    except OSError as exc:
        logger.error("Could not remove or move package directory %s: %s", path, exc)
        return False
    logger.warning("Leftover package directory %s moved to %s", path, stale)
    return True


def _holders_in_client(client, path: Path) -> list[str]:
    """Names of containers with a bind mount at or under `path` (#519)."""
    holders: list[str] = []
    for container in client.containers.list(all=True):
        attrs = getattr(container, "attrs", None) or {}
        for mount in attrs.get("Mounts") or []:
            source = mount.get("Source") or ""
            if not source:
                continue
            src = Path(source)
            if src == path or path in src.parents:
                holders.append(container.name)
                break
    return holders


def _container_holders(path: Path) -> list[str]:
    """Containers that still bind-mount inside `path` (#519).

    A leftover container keeps its bind-mount source alive, so dockerd
    re-creates the directory (as root when the container ran as root) after
    every restart and a plain rename of the package dir fails with EBUSY.
    Callers stop these containers before reclaiming the directory. Docker
    being unavailable is not an error here — there is simply nothing to stop.
    """
    try:
        import docker as docker_sdk  # local: docker may be missing on dev hosts

        client = docker_sdk.from_env()
    except Exception as exc:  # docker missing, socket denied, engine down
        logger.warning("Cannot check which containers use %s: %s", path, exc)
        return []
    try:
        return _holders_in_client(client, path)
    except Exception as exc:
        logger.warning("Could not list containers using %s: %s", path, exc)
        return []
    finally:
        try:
            client.close()
        except Exception:  # closing a broken client is best-effort
            pass


def _stop_containers(names: list[str]) -> list[str]:
    """`docker stop` the named containers; return those that could not be stopped."""
    stuck: list[str] = []
    for name in names:
        try:
            proc = subprocess.run(["docker", "stop", name], capture_output=True, text=True, timeout=60)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.warning("Could not stop container %s: %s", name, exc)
            stuck.append(name)
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-200:]
            logger.warning("docker stop %s failed: %s", name, detail)
            stuck.append(name)
    return stuck


def _docker_root() -> Optional[Path]:
    """Filesystem the Docker daemon writes images and volumes to.

    Images land in `Docker Root Dir`, not in `DATA_DIR`, so the free-space
    reserve has to be checked there too or a 2 GB image fills `/` while the
    preflight reports plenty of room. The path is cached: `docker info` takes
    seconds and the daemon's root does not change while it runs.
    """
    global _DOCKER_ROOT_CACHE
    configured = str(getattr(settings, "PACKAGES_DOCKER_ROOT", "") or "").strip()
    if configured:
        return Path(configured)
    if _DOCKER_ROOT_CACHE is None:
        try:
            proc = subprocess.run(
                ["docker", "info", "--format", "{{.DockerRootDir}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            _DOCKER_ROOT_CACHE = (proc.stdout or "").strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            logger.debug("docker info probe failed", exc_info=True)
            _DOCKER_ROOT_CACHE = ""
    return Path(_DOCKER_ROOT_CACHE) if _DOCKER_ROOT_CACHE else None


def _port_owner(port: int) -> str:
    """Container publishing `port`, for a readable conflict message."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("docker ps probe failed for the port preflight", exc_info=True)
        return ""
    if proc.returncode != 0:
        return ""
    for line in (proc.stdout or "").splitlines():
        name, _, ports = line.partition("\t")
        for chunk in ports.split(","):
            published = chunk.strip().split("->")[0]
            if published.rsplit(":", 1)[-1] == str(port):
                return name.strip()
    return ""


def _preflight_ports(manifest: dict, pkg_id: str) -> None:
    """Fail a fresh install before it downloads anything when a port is taken.

    EthOS embeds the package UI from the port in `ui.port`, so a collision is not
    a cosmetic problem: `docker compose up` dies with
    ``Bind for 127.0.0.1:3000 failed: port is already allocated`` after the files
    are already deployed, which reads like a broken package. Name the port and
    the container holding it instead.
    """
    ports = []
    for candidate in ((manifest.get("ui") or {}).get("port"), (manifest.get("healthcheck") or {}).get("port")):
        try:
            port = int(candidate or 0)
        except (TypeError, ValueError):
            port = 0
        if 0 < port < 65536 and port not in ports:
            ports.append(port)
    for port in ports:
        if package_ports.port_free(port):
            continue
        owner = package_ports.port_owner(port)
        where = f" by {owner}" if owner else ""
        logger.warning("Package %s: port %d is already in use%s", pkg_id, port, where)
        raise PackageError(
            f"Port {port} is already used{where}. {manifest.get('name') or pkg_id} "
            f"needs it for its window — free the port or stop that container first.",
            409,
        )
    logger.debug("Package %s: ports %s are free", pkg_id, ports)


_COMPOSE_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}")


def _resolve_compose_vars(text: str, env: Mapping[str, str]) -> str:
    """Interpolate ``${VAR}`` / ``${VAR:-default}`` the way compose does (#361).

    `docker compose` resolves these from the environment before binding a
    published port (mail-server ships ``"${MAIL_WEBMAIL_PORT:-8096}:80"``), so
    the preflight has to see the same numbers. A variable that is neither set
    nor defaulted stays unresolved — the caller skips the entry instead of
    guessing, exactly like a malformed spec.
    """

    def _sub(match: "re.Match[str]") -> str:
        value = env.get(match.group(1))
        if value:
            return str(value)
        default = match.group(2)
        return default if default else match.group(0)

    return _COMPOSE_VAR_RE.sub(_sub, text)


def _published_ports(compose: dict, env: Optional[Mapping[str, str]] = None) -> list[int]:
    """Every host port a compose document publishes, in file order (#348).

    Covers the short syntax (``"8096:80"``, ``"127.0.0.1:8096:80"``, ranges
    like ``"8090-8095:80"``), protocol suffixes (``/udp``) and the long syntax
    (``{published: "8096", target: 80}``). Entries without a host side (a bare
    container port publishes on a random host port) are skipped. Ranges wider
    than 1024 ports are ignored — no real package publishes that many.

    Variable-based host ports (``"${VAR:-8096}:80"``) are interpolated against
    `env` — the same environment `docker compose` sees; without `env` the
    process environment is used. An unresolvable variable skips the entry (#361).
    """
    ports: list[int] = []
    active_env: Mapping[str, str] = os.environ if env is None else env

    def _add(port: int) -> None:
        if 0 < port < 65536 and port not in ports:
            ports.append(port)

    def _add_host_side(host: str) -> None:
        host = _resolve_compose_vars(host.strip(), active_env)
        if not host or "${" in host:
            return  # empty, or a variable with no value and no default
        if "-" in host:
            lo, _, hi = host.partition("-")
            try:
                start, end = int(lo), int(hi)
            except ValueError:
                return
            if 0 < start <= end < 65536 and end - start <= 1024:
                for port in range(start, end + 1):
                    _add(port)
            return
        if host.isdigit():
            _add(int(host))

    services = (compose or {}).get("services") or {}
    for service in services.values():
        for spec in (service or {}).get("ports") or []:
            if isinstance(spec, dict):
                _add_host_side(str(spec.get("published") or ""))
                continue
            if not isinstance(spec, str):
                continue
            body = spec.split("/", 1)[0]  # drop the /udp, /tcp protocol suffix
            # Interpolate before splitting on ":" — `${VAR:-8096}` contains a colon
            # that would otherwise cut the variable in half (#361).
            body = _resolve_compose_vars(body, active_env)
            parts = body.split(":")
            if len(parts) < 2:
                continue  # container port only — random host port
            _add_host_side(parts[-2])
    return ports


async def _preflight_compose_ports(
    manifest: dict,
    pkg_id: str,
    extra_skip: Optional[set[int]] = None,
    allow_own: bool = False,
) -> None:
    """Fail a compose install/update before download/deploy when a published port is taken (#348, #363).

    `_preflight_ports` only knows the manifest's ui/healthcheck ports, and a
    compose package re-maps those (`_port_plan`). Every *other* published host
    port (mail-server's SMTP 25/465/587, IMAPS 993, webmail 8096, …) has no
    re-map path: a collision would die inside `docker compose up` with a raw
    docker bind error after the files were deployed. Fetch the compose file
    first and check all of its published ports here instead.

    `extra_skip` carries ports the existing record already remaps (update:
    the generated override publishes the remapped port, not the compose one),
    so a stable remap never blocks an update (#363). `allow_own` (update only)
    ignores ports held by containers of this package's own compose project:
    update stops those containers right before `up -d`, so a package like
    mail-server (whose fixed published ports 25/465/587/993 stay bound while
    the old version runs) must not be blocked by itself (#414).
    """
    compose = manifest.get("compose")
    url = compose.get("url") if isinstance(compose, dict) else ""
    url = url or str(manifest.get("compose_url") or "")
    if not url:
        return  # `compose: true` or no compose — nothing to parse before staging
    try:
        data = await asyncio.to_thread(package_repo.get_bytes, url, settings.PACKAGES_MAX_ARTIFACT_BYTES)
        compose_doc = yaml.safe_load(data) or {}
    except (PackageError, OSError, yaml.YAMLError) as exc:
        # Staging re-downloads and verifies the file; a fetch problem there
        # surfaces the real error, so the preflight stays best-effort.
        logger.warning("Package %s: compose port preflight skipped (%s)", pkg_id, exc)
        return
    skip = set()
    for section in ("ui", "healthcheck"):
        try:
            port = int((manifest.get(section) or {}).get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if port:
            skip.add(port)
    skip |= set(extra_skip or ())
    for port in _published_ports(compose_doc):
        if port in skip:
            continue  # `_port_plan` re-maps a busy ui/healthcheck port instead
        if package_ports.port_free(port):
            continue
        owner = package_ports.port_owner(port)
        if allow_own and owner and package_ports.port_owner_project(port, owner) == pkg_id:
            logger.debug(
                "Package %s: port %d is held by its own container %s; update recreates it", pkg_id, port, owner
            )
            continue
        where = f" by {owner}" if owner else ""
        logger.warning("Package %s: compose publishes busy port %d%s", pkg_id, port, where)
        raise PackageError(
            f"Port {port} is already used{where}. {manifest.get('name') or pkg_id} "
            f"publishes it in docker-compose.yml — free the port or stop that container first.",
            409,
        )
    logger.debug("Package %s: all published compose ports are free", pkg_id)


def _host_cpu_count() -> int:
    """CPUs the Docker daemon can schedule against (#353).

    `docker compose` rejects a service pinning more CPUs than the host has
    (`range of CPUs is from 0.01 to 2.00, as there are only 2 CPUs available`),
    so the preflight compares against the same number.
    """
    try:
        return len(os.sched_getaffinity(0)) or os.cpu_count() or 1
    except (AttributeError, OSError, ValueError):
        return os.cpu_count() or 1


def _host_mem_bytes() -> int:
    """Total host RAM in bytes from /proc/meminfo; 0 when unreadable (#353).

    0 means "unknown" — the memory check is then skipped rather than guessing.
    """
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError) as exc:
        logger.debug("Could not read MemTotal for the resource preflight", exc_info=True)
    return 0


_MEM_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def _parse_mem_limit(value: Any) -> Optional[int]:
    """Docker memory string (``3g``, ``512m``, ``1.5g``, plain bytes) → bytes.

    Returns None for values that are not a recognisable size, so the check
    stays best-effort and `docker compose` itself reports malformed input.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip().lower()
    if not text:
        return None
    unit = text[-1] if text[-1] in _MEM_UNITS else ""
    number = text[:-1] if unit else text
    try:
        parsed = float(number)
    except ValueError:
        return None
    if parsed <= 0:
        return None
    return int(parsed * _MEM_UNITS[unit])


def _check_compose_resource_caps(
    compose_text: str,
    pkg_id: str,
    host_cpus: Optional[int] = None,
    host_mem_bytes: Optional[int] = None,
) -> None:
    """Fail before deploy when a service pins more cpus/mem_limit than the host has (#353).

    plex/jellyfin pin `cpus: 3.0` for real NAS hosts; on a smaller machine
    (the 2-vCPU QA VM included) `docker compose up` dies with a raw docker CPU
    range error at the start step. Name the offending service, field, requested
    value and host capacity instead — clamping would silently change resource
    semantics, so an early actionable error is the safer default.
    """
    try:
        compose_doc = yaml.safe_load(compose_text) or {}
    except yaml.YAMLError:
        return  # `enforce_compose` reports the malformed YAML with the real error
    if not isinstance(compose_doc, dict):
        return
    services = compose_doc.get("services")
    if not isinstance(services, dict):
        return
    cpus_cap = host_cpus if host_cpus is not None else _host_cpu_count()
    mem_cap = host_mem_bytes if host_mem_bytes is not None else _host_mem_bytes()
    problems: list[str] = []
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        cpus = service.get("cpus")
        if cpus is not None:
            try:
                cpus_value = float(cpus)
            except (TypeError, ValueError):
                cpus_value = None  # malformed — docker compose reports it
            if cpus_value is not None and cpus_value > cpus_cap:
                problems.append(f"service {name!r} pins cpus: {cpus} but the host has only {cpus_cap} CPU(s)")
        mem_limit = service.get("mem_limit")
        if mem_limit is not None and mem_cap:
            mem_bytes = _parse_mem_limit(mem_limit)
            if mem_bytes is not None and mem_bytes > mem_cap:
                problems.append(
                    f"service {name!r} pins mem_limit: {mem_limit} but the host has only "
                    f"{mem_cap / 1024**3:.1f} GiB of RAM"
                )
    if problems:
        logger.warning("Package %s: compose resource caps exceed the host: %s", pkg_id, "; ".join(problems))
        raise PackageError(
            f"{pkg_id} cannot run on this host: "
            + "; ".join(problems)
            + ". Lower cpus/mem_limit in docker-compose.yml or install on a larger host.",
            409,
        )


def _preflight_start_ports(pkg_id: str, path: Path) -> None:
    """Fail `start`/`restart` before `up -d` when a published host port is taken (#361).

    A port can be occupied after the install (another compose project, a dev
    server, a hand-added container); without this check `docker compose up`
    dies with a raw bind error and leaves partial containers that block the
    retry. Ports remapped in the record are skipped — the generated override
    publishes the remapped port instead of the compose file's. Ports held by
    the package's own running containers are skipped too (#414): `restart`
    force-recreates those containers, so they must not block themselves.
    """
    try:
        compose = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Package %s: start port preflight skipped (%s)", pkg_id, exc)
        return  # `up` reports a malformed compose file with the real error
    record = packages_store.get_package(pkg_id)
    remapped = set(_recorded_mapping(record))
    for port in _published_ports(compose, env=_compose_env(pkg_id)):
        if port in remapped:
            continue  # the override publishes a different host port for it
        if package_ports.port_free(port):
            continue
        owner = package_ports.port_owner(port)
        if owner and package_ports.port_owner_project(port, owner) == pkg_id:
            logger.debug(
                "Package %s: port %d is held by its own container %s; start/restart replaces it", pkg_id, port, owner
            )
            continue
        where = f" by {owner}" if owner else ""
        logger.warning("Package %s: start blocked, published port %d is busy%s", pkg_id, port, where)
        raise PackageError(
            f"Port {port} is already used{where}. {(record or {}).get('name') or pkg_id} "
            f"publishes it in docker-compose.yml — free the port or stop that container first.",
            409,
        )
    logger.debug("Package %s: all published compose ports are free for start", pkg_id)


async def _cleanup_failed_containers(pkg_id: str, compose_path: Path, job_id: Optional[str] = None) -> None:
    """Best-effort `docker compose down` after a failed install (#348).

    A failed `pull`/`up -d` can leave containers from the attempt running (a
    partially started `up -d` keeps what came up before the failure), and those
    block the retry with name/port conflicts. Volumes are kept — only the
    containers go, so a retry after freeing the port is idempotent.
    """
    try:
        await _compose(pkg_id, compose_path, "down", "--remove-orphans")
        package_jobs.log(job_id, "cleaned up containers from the failed attempt")
    except PackageError as exc:
        logger.warning("Package %s: post-failure container cleanup failed: %s", pkg_id, exc.detail)


def _reserved_ports(pkg_id: str) -> set:
    """Host ports the *other* installed packages claim, so two installs cannot
    pick the same remapped port. Shared with the venv runtime (#375)."""
    return package_ports.reserved_ports(pkg_id)


def _read_compose(package_dir: Path) -> Optional[dict]:
    """Parsed compose document of a deployed package, or None when unreadable."""
    compose_path = Path(package_dir) / "docker-compose.yml"
    try:
        return yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.error("Could not read %s for the override: %s", compose_path, exc, exc_info=True)
        return None


def _recorded_mapping(record: Optional[dict]) -> dict[int, int]:
    """Port remap a record already carries, as `{old: new}` for the override.

    New records keep the full mapping (`port_remap.mapping`, health port
    included); older ones only know the UI port, which is still enough to keep
    the published port stable when the override is rewritten for the GPU.
    """
    remap = (record or {}).get("port_remap") or {}
    raw = remap.get("mapping")
    if isinstance(raw, dict):
        mapping: dict[int, int] = {}
        for key, value in raw.items():
            try:
                mapping[int(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return mapping
    try:
        old = int(remap.get("from") or 0)
        new = int(remap.get("to") or 0)
    except (TypeError, ValueError):
        return {}
    return {old: new} if old and new and old != new else {}


def _write_overrides(
    pkg_id: str, manifest: dict, package_dir: Path, mapping: Optional[dict[int, int]] = None
) -> tuple[str, dict]:
    """Write the generated compose override (port remap + GPU passthrough).

    Returns `(text, gpu_summary)`; text is "" when the package needs neither, in
    which case a stale override file is removed.
    """
    compose = _read_compose(package_dir)
    gpu_fragment = package_gpu.fragment(manifest)
    gpu_state = package_gpu.summary(manifest, additions=gpu_fragment)
    text = ""
    if compose is not None:
        text = package_ports.build_override(compose, mapping or {}, gpu_fragment)
        package_ports.write_override(package_dir, text)
    return text, gpu_state


def _refresh_gpu_override(pkg_id: str, record: Optional[dict]) -> tuple[bool, dict]:
    """Re-plan the GPU part before a start/restart.

    A driver or a GPU can appear after the install, and `/dev/dri` permissions
    change with a `usermod` — so the devices are re-probed on every start. The
    published port is *not* re-planned here (that stays with `repair_ports`, so
    a briefly busy port can never silently move the UI).
    """
    if not record or not package_gpu.requested(record):
        return False, {}
    package_dir = packages_store.package_dir(pkg_id)
    compose = _read_compose(package_dir)
    if compose is None:
        return False, {}
    before = ""
    try:
        path = package_ports.override_path(package_dir)
        if path.exists():
            before = path.read_text(encoding="utf-8")
    except OSError:
        logger.debug("Could not read the previous override for %s", pkg_id, exc_info=True)
    gpu_fragment = package_gpu.fragment(record)
    gpu_state = package_gpu.summary(record, additions=gpu_fragment)
    text = package_ports.build_override(compose, _recorded_mapping(record), gpu_fragment)
    if text != before:
        package_ports.write_override(package_dir, text)
        logger.info(
            "Package %s: GPU override refreshed (applied=%s devices=%s)",
            pkg_id,
            gpu_state.get("applied"),
            gpu_state.get("devices"),
        )
    return text != before, gpu_state


def _port_plan(pkg_id: str, manifest: dict, package_dir: Path, *, previous: Optional[dict] = None) -> dict:
    """Effective host ports for a package, re-mapping a busy one instead of failing.

    Signed compose files publish a fixed port, and that port is regularly taken
    by another project on the host. When that happens the *published* side is
    remapped (a `docker-compose.override.yml` with `ports: !override`) and the
    new port goes into the record, which the window, the proxy and the health
    probe read. Returns `{"ui": port|None, "healthcheck": port|None, "remap": {}}`
    — `remap` is `{old: new}` and empty when nothing changed.
    """
    ui = manifest.get("ui") or {}
    health = manifest.get("healthcheck") or {}

    def _as_port(value) -> int:
        try:
            port = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return port if 0 < port < 65536 else 0

    ui_port = _as_port(ui.get("port"))
    health_port = _as_port(health.get("port"))
    plan = {"ui": ui_port or None, "healthcheck": health_port or None, "remap": {}}
    if not ui_port:
        return plan

    reserved = _reserved_ports(pkg_id)
    keep = _as_port((previous or {}).get("to"))
    if keep and keep not in reserved and package_ports.port_free(keep):
        # Sticky: the URL the user already opened keeps working across updates.
        new_port = keep
    elif not package_ports.port_free(ui_port) or ui_port in reserved:
        try:
            new_port = package_ports.allocate_port(ui_port, reserved=reserved)
        except ValueError:
            owner = package_ports.port_owner(ui_port)
            where = f" by {owner}" if owner else ""
            raise PackageError(
                f"Port {ui_port} is already used{where} and no free port was found "
                f"nearby. Free the port or stop that container first.",
                409,
            ) from None
    else:
        return plan

    compose_path = Path(package_dir) / "docker-compose.yml"
    try:
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.error("Package %s: could not read the compose file for the port remap: %s", pkg_id, exc, exc_info=True)
        compose = {}
    mapping = {ui_port: new_port}
    if health_port and health_port != ui_port and not package_ports.port_free(health_port):
        mapping[health_port] = package_ports.allocate_port(health_port, reserved=reserved | {new_port})
    text = package_ports.build_override(compose, mapping)
    if not text:
        # Nothing in the compose file publishes that port (e.g. the UI is served
        # through the package proxy) — leave the record alone.
        logger.warning("Package %s: port %d is busy but no compose mapping uses it", pkg_id, ui_port)
        return plan
    owner = package_ports.port_owner(ui_port)
    logger.info(
        "Package %s: host port %d is in use%s — published on %d instead",
        pkg_id,
        ui_port,
        f" by {owner}" if owner else "",
        new_port,
    )
    plan["ui"] = new_port
    if health_port == ui_port:
        plan["healthcheck"] = new_port
    plan["remap"] = {ui_port: new_port}
    plan["mapping"] = mapping
    plan["reserved"] = sorted(mapping.values())
    return plan


def _apply_port_plan(record: dict, plan: dict) -> dict:
    """Copy the record with the effective ports (never mutates the manifest)."""
    ui_port = plan.get("ui")
    if not ui_port:
        return record
    record["ui"] = {**(record.get("ui") or {}), "port": ui_port}
    if record.get("healthcheck") and plan.get("healthcheck"):
        record["healthcheck"] = {**(record.get("healthcheck") or {}), "port": plan["healthcheck"]}
    if plan.get("remap"):
        record["port_remap"] = {
            "from": next(iter(plan["remap"])),
            "to": ui_port,
            "reserved": plan.get("reserved") or [],
            "mapping": {str(old): str(new) for old, new in (plan.get("mapping") or {}).items()},
        }
    return record


def _preflight_disk(pkg_id: str) -> None:
    """Refuse an install/update that cannot fit the configured free-space reserve.

    Pulling images and writing a wheelhouse is the heaviest write the core does;
    a package that dies at 90 % leaves containers and partial state behind, so
    the reserve is checked before anything is downloaded — on the package store
    **and** on the Docker root, which is usually a different filesystem.
    """
    required_mb = max(0, int(settings.PACKAGES_MIN_FREE_MB))
    if required_mb <= 0:
        return
    targets = [Path(settings.DATA_DIR)]
    root = _docker_root()
    if root is not None and str(root) not in {str(t) for t in targets}:
        targets.append(root)
    for target in targets:
        try:
            free = shutil.disk_usage(str(target)).free
        except OSError:
            logger.warning("Cannot read free space for %s", target, exc_info=True)
            continue
        if free < required_mb * 1024 * 1024:
            raise PackageError(
                f"Not enough free disk space for {pkg_id} on {target}: "
                f"{free // (1024 * 1024)} MB available, {required_mb} MB required. "
                f"Free some space and retry",
                507,
            )


def _runtime(record: dict) -> str:
    return str(record.get("runtime") or "compose")


def compose_file(pkg_id: str) -> Optional[Path]:
    check_pkg_id(pkg_id)
    path = packages_store.package_dir(pkg_id) / "docker-compose.yml"
    return path if path.exists() else None


def _compose_cmd(pkg_id: str, path: Path, *args: str) -> list[str]:
    """Compose invocation, including the generated port override when present.

    `docker compose` only auto-loads `docker-compose.override.yml` for the
    default file name, and this one has to be explicit: it is what moves a
    package's published host port when the requested one is taken.
    """
    cmd = ["docker", "compose", "-f", str(path)]
    override = package_ports.override_path(path.parent)
    if override.exists():
        cmd += ["-f", str(override)]
    return [*cmd, "-p", pkg_id, *args]


def _settings_defs(record: Optional[dict]) -> list[dict]:
    """Settings a package declared (the manifest copy is kept in the record)."""
    defs = (record or {}).get("settings") or []
    return [d for d in defs if isinstance(d, dict) and d.get("key") and d.get("env")]


def validate_settings_values(
    definitions: list[dict], provided: Optional[dict], *, base: Optional[dict] = None, enforce_required: bool = True
) -> dict:
    """Merge settings over their current values/defaults and validate them.

    `provided` may only contain declared keys. Values are always strings and the
    declared length limits are enforced here, so a broken client cannot push an
    oversized value into the package record. Secrets are never logged.
    """
    if provided is not None and not isinstance(provided, dict):
        raise PackageError("Settings must be an object", 400)
    known = {str(d["key"]) for d in definitions}
    unknown = sorted({str(key) for key in (provided or {})} - known)
    if unknown:
        raise PackageError(f"Unknown setting: {unknown[0]}", 400)
    merged = {str(key): str(value) for key, value in (base or {}).items() if str(key) in known}
    merged.update({str(key): str(value) for key, value in (provided or {}).items()})
    values: dict[str, str] = {}
    for definition in definitions:
        key = str(definition["key"])
        label = str(definition.get("label") or key)
        value = str(merged.get(key) or definition.get("default") or "")
        if definition.get("required") and not value:
            if enforce_required:
                raise PackageError(f"{label} is required", 400)
            logger.warning("Package setting %s is empty; the service may refuse to start", key)
        if value:
            minimum = int(definition.get("min_length") or 0)
            maximum = int(definition.get("max_length") or 256)
            if len(value) < minimum:
                raise PackageError(f"{label} must be at least {minimum} characters", 400)
            if len(value) > maximum:
                raise PackageError(f"{label} must be at most {maximum} characters", 400)
        values[key] = value
    return values


def default_data_dir(pkg_id: str) -> Path:
    """Where a package's data lives when the admin did not pick a folder.

    Follows Settings → Packages (`packages_store.data_root()`); existing
    packages keep the absolute path recorded with them.
    """
    return packages_store.data_root() / pkg_id


def _validate_host_folder(raw: str, field: str = "Data folder") -> Path:
    """Shared checks for a folder an admin may pick on the NAS."""
    if not isinstance(raw, str):
        raise PackageError(f"{field} must be a path", 400)
    text = raw.strip()
    if not text:
        raise PackageError(f"{field} must not be empty", 400)
    if "\x00" in text:
        raise PackageError(f"{field} contains an invalid character", 400)
    candidate = Path(os.path.expanduser(text))
    if not candidate.is_absolute():
        raise PackageError(f"{field} must be an absolute path", 400)
    resolved = candidate.resolve()
    data_root = settings.DATA_DIR.resolve()
    roots = (Path("/home"), Path("/mnt"), Path("/media"), data_root)
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise PackageError(
            f"{field} must be inside /home, /mnt, /media or the EthOS data folder",
            400,
        )
    if resolved in (Path("/home"), Path("/mnt"), Path("/media"), data_root):
        raise PackageError("Choose a folder below that path, not the root itself", 400)
    packages_root = packages_store.PACKAGES_ROOT.resolve()
    forbidden = (packages_root / "apps", packages_root / ".staging", packages_root / ".backup")
    if any(resolved == item or item in resolved.parents for item in forbidden):
        raise PackageError(f"{field} cannot be inside the package installation area", 400)
    return resolved


# Ownership marker inside a package data folder. Its content is the package id;
# `uninstall(remove_data=1)` only deletes folders carrying this package's marker
# (or empty ones / the EthOS-managed default tree). Introduced after the
# 2026-12-18 incident where removing a package swept away an admin's whole
# /mnt/SharedDrive/Drive because the record pointed at it (#173).
DATA_MARKER_NAME = ".ethos-package-data"


def _read_data_marker(path: Path) -> Optional[str]:
    """The package id stamped in a data folder's ownership marker, or None."""
    try:
        text = (path / DATA_MARKER_NAME).read_text(encoding="utf-8")
    except OSError:
        return None
    text = text.strip()
    return text or None


def _write_data_marker(path: Path, pkg_id: str) -> None:
    """Stamp folder ownership so a later uninstall may delete it.

    Adoption is deliberate: folders recorded for a package before markers
    existed get the marker on first use (update/repair/start). A marker
    belonging to another package is never overwritten.
    """
    marker = path / DATA_MARKER_NAME
    try:
        if marker.exists():
            if _read_data_marker(path) != pkg_id:
                logger.warning("Data folder %s already belongs to another package; keeping its marker", path)
            return
        marker.write_text(f"{pkg_id}\n", encoding="utf-8")
    except OSError:
        logger.warning("Could not write the data ownership marker in %s", path, exc_info=True)


def _check_folder_available(path: Path, pkg_id: str) -> None:
    """Refuse a data folder that holds files EthOS packages did not create.

    A freshly picked folder may only be adopted when it does not exist, is
    empty, or already carries this package's marker. Anything else — including
    a folder another package owns — is rejected with the exact path in the
    message so the admin can see what was protected.
    """
    if not path.exists():
        return
    owner = _read_data_marker(path)
    if owner == pkg_id:
        return
    if owner is not None:
        raise PackageError(f"The data folder {path} already belongs to package {owner!r}", 400)
    try:
        entries = [entry for entry in path.iterdir() if entry.name != DATA_MARKER_NAME]
    except OSError as exc:
        raise PackageError(
            f"Cannot verify whether the data folder {path} is empty: {exc.strerror or exc}", 400
        ) from exc
    if entries:
        raise PackageError(
            f"The data folder {path} already contains files that no EthOS package created. "
            "Choose an empty folder or the default one — deleting package data must never "
            "sweep away your own files.",
            400,
        )


def _data_folder_deletable(path: Path, pkg_id: str) -> bool:
    """True when `uninstall` may delete `path`: this package's marker, empty,
    or the EthOS-managed default folder for this package.

    A folder carrying another package's marker is never deletable, and an
    unmarked non-empty folder outside the default tree is kept (the incident
    case). Unreadable folders are kept too — when ownership cannot be proven,
    the files stay.
    """
    if not path.exists():
        return True
    owner = _read_data_marker(path)
    if owner is not None:
        return owner == pkg_id
    if path == default_data_dir(pkg_id):
        return True
    try:
        entries = list(path.iterdir())
    except OSError:
        logger.warning("Cannot list the data folder %s; keeping it", path, exc_info=True)
        return False
    return not entries


def validate_data_dir(pkg_id: str, value, recorded: bool = False) -> Path:
    """Resolve the host folder a package may keep its data in.

    Admins may pick any folder under /home, /mnt, /media or the EthOS data root,
    but never a root itself, the package installation area or a path outside
    those trees. An empty value means the package's default folder.

    A freshly picked folder must also pass the ownership check: an existing
    non-empty folder without this package's marker is refused (#173). Pass
    ``recorded=True`` for folders already stored in the package record
    (update/repair/start/inventory/uninstall) — those keep the path safety
    checks but skip the ownership gate, so legacy installs keep working and
    `ensure_data_dir` can adopt their folder on next use.
    """
    default = default_data_dir(pkg_id)
    if value is None:
        return default
    if not isinstance(value, str):
        raise PackageError("Data folder must be a path", 400)
    if not value.strip():
        return default
    resolved = _validate_host_folder(value, "Data folder")
    if not recorded:
        _check_folder_available(resolved, pkg_id)
    return resolved


def validate_data_root(value) -> str:
    """Validate the global default folder; '' restores the built-in root."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PackageError("Default data folder must be a path", 400)
    if not value.strip():
        return ""
    return str(_validate_host_folder(value, "Default data folder"))


def ensure_data_dir(path: Path, data: Optional[dict] = None, pkg_id: Optional[str] = None) -> None:
    """Create the data folder and let the container user write to it.

    Some images run as a fixed non-root uid (Grafana 13 is uid 472) and never
    start as root, so they cannot take ownership of a bind mount the way a named
    volume allows. EthOS cannot chown either (it is not root), but it owns the
    folder and can grant exactly that uid/gid through a POSIX ACL without making
    the folder world-writable. Without `setfacl` the folder uses safe permissions
    (0o750) instead of making it world-writable.
    """
    created = not path.exists()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PackageError(
            f"Cannot create the data folder {path}: {exc.strerror or exc}",
            400,
        ) from exc
    if created:
        try:
            path.chmod(0o775)
        except OSError:
            logger.warning("Could not set permissions on the data folder %s", path, exc_info=True)
    if pkg_id:
        # Stamp ownership (and adopt folders recorded before markers existed)
        # so `uninstall(remove_data=1)` can prove the files are the package's.
        _write_data_marker(path, str(pkg_id))
    uid = (data or {}).get("uid")
    gid = (data or {}).get("gid")
    if uid is None and gid is None:
        return
    entries = []
    if uid is not None:
        entries.append(f"u:{int(uid)}:rwx")
    if gid is not None:
        entries.append(f"g:{int(gid)}:rwx")
    args = ["setfacl"]
    for entry in entries:
        args += ["-m", entry]
    for entry in entries:
        args += ["-m", f"d:{entry}"]
    args += ["--", str(path)]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise OSError((proc.stderr or proc.stdout or "setfacl failed").strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("Could not set the data folder ACL on %s (%s); using safe permissions instead", path, exc)
        try:
            path.chmod(0o750)
        except OSError:
            logger.warning("Could not set safe permissions on %s", path, exc_info=True)
        return
    logger.info("Data folder %s: ACL granted to uid=%s gid=%s", path, uid, gid)


def _compose_env(pkg_id: Optional[str] = None) -> dict:
    """Environment for `docker compose`, including the EthOS service identity.

    Compose interpolates `${VAR}` from this environment, so a manifest can run its
    container with the same uid/gid as EthOS (`PUID: "${ETHOS_SERVICE_UID}"`) and
    files it creates on /mnt or /media stay editable by the NAS and its accounts.
    A package's user settings and data folder are added too: `${GF_SECURITY_ADMIN_PASSWORD}`
    and `${ETHOS_PACKAGE_DATA_DIR}` in the signed compose file resolve to the values
    stored with the package record.
    """
    return package_env.compose_env(pkg_id)


def _run_compose(cmd: list[str], env: Optional[dict] = None, timeout: int = COMPOSE_TIMEOUT):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


async def _compose(pkg_id: str, path: Path, *args: str, timeout: int = COMPOSE_TIMEOUT) -> None:
    try:
        proc = await asyncio.to_thread(_run_compose, _compose_cmd(pkg_id, path, *args), _compose_env(pkg_id), timeout)
    except FileNotFoundError:
        raise PackageError("docker is not available on this system", 503) from None
    except subprocess.TimeoutExpired as exc:
        raise PackageError(f"docker compose {args[0]} timed out", 504) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise PackageError(f"docker compose {args[0]} failed: {detail}", 500)


async def _compose_pull(pkg_id: str, path: Path, job_id: str) -> None:
    """Pull the package images as their own step (#52).

    `docker compose up -d` blocks on the image pull inside the shared 300 s
    COMPOSE_TIMEOUT, so a big image or a throttled registry link fails the whole
    install even though the pull would finish. Pull first with a longer,
    configurable timeout (ETHOS_PACKAGE_PULL_TIMEOUT) and one retry; `up -d`
    then finds the images local and starts quickly.
    """
    package_jobs.set_step(job_id, "pull")
    timeout = settings.PACKAGE_PULL_TIMEOUT
    detail, status = "", 500
    for attempt in (1, 2):
        try:
            await _compose(pkg_id, path, "pull", timeout=timeout)
            return
        except PackageError as exc:
            detail, status = exc.detail, exc.status
            if attempt == 1:
                logger.warning("Package %s: image pull failed (%s); retrying once", pkg_id, detail)
                package_jobs.log(job_id, f"image pull failed ({detail}) — retrying once")
    raise PackageError(
        f"Image pull failed after 2 attempts: {detail} — the registry link may be "
        "slow or throttled; check the network and retry the install.",
        status,
    )


async def _status(pkg_id: str, record: Optional[dict] = None) -> str:
    record = record if record is not None else packages_store.get_package(pkg_id)
    if record and _runtime(record) == "venv":
        return package_runtime.status(pkg_id)
    if record and _runtime(record) == "files":
        return "ready"
    if compose_file(pkg_id) is None:
        return "not_configured"
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            ["docker", "compose", "ls", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except Exception:
        logger.debug("compose status probe failed for %s", pkg_id, exc_info=True)
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    try:
        for project in json.loads(proc.stdout or "[]"):
            if project.get("Name") == pkg_id:
                status = str(project.get("Status") or "").lower()
                if "running" in status:
                    return "running"
                if "exited" in status or "created" in status:
                    return "stopped"
                return status or "unknown"
    except ValueError:
        return "unknown"
    return "stopped"


def _parse_compose_ps(raw: str) -> list[dict]:
    """Parse `docker compose ps --format json` (a JSON array or one object per line)."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _container_view(row: dict) -> dict:
    exit_code = row.get("ExitCode")
    return {
        "name": str(row.get("Name") or row.get("Service") or ""),
        "service": str(row.get("Service") or ""),
        "state": str(row.get("State") or ""),
        "health": str(row.get("Health") or ""),
        "exit_code": exit_code if isinstance(exit_code, int) else None,
    }


def aggregate_health(containers: list[dict]) -> str:
    """`unhealthy` wins, then `starting`, then `healthy`, otherwise `none`."""
    health = [str(item.get("health") or "") for item in containers if item.get("health")]
    if "unhealthy" in health:
        return "unhealthy"
    if "starting" in health:
        return "starting"
    if health and all(item == "healthy" for item in health):
        return "healthy"
    return "none"


async def compose_ps(pkg_id: str, *, is_compose: Optional[bool] = None) -> list[dict]:
    """Per-container rows for a compose package (empty list when the probe fails)."""
    check_pkg_id(pkg_id)
    if is_compose is False or compose_file(pkg_id) is None:
        return []
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            ["docker", "compose", "-p", pkg_id, "ps", "--format", "json", "--all"],
            capture_output=True,
            text=True,
            timeout=20,
            env=_compose_env(pkg_id),
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("compose ps probe failed for %s", pkg_id, exc_info=True)
        return []
    if proc.returncode != 0:
        logger.debug("compose ps for %s exited %s: %s", pkg_id, proc.returncode, (proc.stderr or "").strip()[:200])
        return []
    return [_container_view(row) for row in _parse_compose_ps(proc.stdout)]


async def package_status(pkg_id: str) -> dict:
    check_pkg_id(pkg_id)
    record = packages_store.get_package(pkg_id)
    runtime = _runtime(record or {})
    containers = await compose_ps(pkg_id, is_compose=runtime == "compose")
    return {
        "package": pkg_id,
        "status": await _status(pkg_id, record),
        "runtime": runtime,
        "health": aggregate_health(containers),
        "containers": containers,
    }


async def repair_ports(pkg_id: str) -> dict:
    """Re-align a package's published host port (and GPU devices) with reality.

    The port is chosen at install time, but it can be lost later: a NAS boot may
    start another compose project first, a user starts a dev server, or someone
    adds a container by hand. The package container then dies on a port it can no
    longer bind. This re-plans the mapping (keeping the current remap while it is
    free, otherwise picking a new one), rewrites the override, updates the record
    and recreates the service when the published port changed.

    The same pass re-probes the GPU: installing a driver or joining the `render`
    group takes effect here, which is why Packages labels the action “Repair
    ports & devices”.
    """
    check_pkg_id(pkg_id)
    record = packages_store.get_package(pkg_id)
    if not record:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    if not compose_file(pkg_id):
        raise PackageError("Only compose packages publish a host port", 400)
    target = packages_store.package_dir(pkg_id)
    previous_port = int((record.get("ui") or {}).get("port") or 0)
    plan = _port_plan(pkg_id, record, target, previous=record.get("port_remap"))
    updated = _apply_port_plan({**record}, plan)
    new_port = int((updated.get("ui") or {}).get("port") or 0)
    changed = bool(new_port and new_port != previous_port)
    if changed or plan.get("remap"):
        packages_store.replace_package(updated)
    _, gpu_state = _write_overrides(pkg_id, updated, target, plan.get("mapping") or _recorded_mapping(updated))
    gpu_changed = gpu_state != (record.get("gpu") or {})
    if gpu_state and (gpu_changed or updated.get("gpu") != gpu_state):
        updated = {**updated, "gpu": gpu_state}
        packages_store.replace_package(updated)
    if record.get("data"):
        # The folder is already recorded for this package; ownership is proven
        # by the marker (adopted here if missing), not by re-asking the admin.
        folder = validate_data_dir(pkg_id, record.get("data_dir"), recorded=True)
        await asyncio.to_thread(ensure_data_dir, folder, record.get("data"), pkg_id)
    path = compose_file(pkg_id)
    if path is None:  # pragma: no cover - guarded above
        raise PackageError("Only compose packages publish a host port", 400)
    recreated = changed or gpu_changed
    await _compose(pkg_id, path, "up", "-d", *(["--force-recreate"] if recreated else []))
    logger.info(
        "Package %s: port/device repair finished (port %s -> %s, gpu=%s, recreated=%s)",
        pkg_id,
        previous_port,
        new_port or previous_port,
        gpu_state.get("applied"),
        recreated,
    )
    return {
        "id": pkg_id,
        "name": updated.get("name") or pkg_id,
        "port": new_port or previous_port,
        "previous_port": previous_port,
        "remapped": bool(plan.get("remap")),
        "gpu": gpu_state or None,
        "recreated": recreated,
    }


async def compose_action(pkg_id: str, action: str) -> dict:
    check_pkg_id(pkg_id)
    if action not in {"start", "stop", "restart"}:
        raise PackageError("Action must be start, stop or restart", 400)
    record = packages_store.get_package(pkg_id)
    if record and _runtime(record) == "files":
        raise PackageError("This package has no service to start or stop", 400)
    if record and _runtime(record) == "venv":
        if action == "stop":
            await package_runtime.stop(pkg_id)
        elif action == "start":
            await package_runtime.start(pkg_id, record)
        else:
            await package_runtime.restart(pkg_id)
        state = package_runtime.status(pkg_id)
        emit_event("info", f"Package {action}", f"{pkg_id}: {state}", source="packages")
        return {"ok": True, "package": pkg_id, "action": action, "status": state}
    path = compose_file(pkg_id)
    if path is None:
        return {"ok": True, "package": pkg_id, "action": action, "status": "not_configured"}
    if action in {"start", "restart"} and record and record.get("data"):
        # Re-assert the folder ACL: an existing install may predate the uid/gid
        # in the manifest, and a start is the natural moment to repair it.
        # Recorded folder — skip the ownership gate, adopt the marker here.
        folder = validate_data_dir(pkg_id, record.get("data_dir"), recorded=True)
        await asyncio.to_thread(ensure_data_dir, folder, record.get("data"), pkg_id)
    if action in {"start", "restart"} and record and package_gpu.requested(record):
        # A GPU or driver can appear after the install; keep the record in sync
        # and let `up -d` recreate the container when the devices changed.
        gpu_changed, gpu_state = _refresh_gpu_override(pkg_id, record)
        if gpu_state and (gpu_changed or record.get("gpu") != gpu_state):
            packages_store.replace_package({**record, "gpu": gpu_state})
    args = {"start": ("up", "-d"), "stop": ("down",), "restart": ("up", "-d", "--force-recreate")}[action]
    if action in {"start", "restart"}:
        # A port taken after the install would otherwise die inside `up -d`
        # with a raw bind error and partial containers (#361).
        _preflight_start_ports(pkg_id, path)
    try:
        await _compose(pkg_id, path, *args)
    except PackageError:
        if action in {"start", "restart"}:
            # Same cleanup as the install path: remove whatever the failed
            # `up -d` started so a retry after freeing the port passes (#361).
            await _cleanup_failed_containers(pkg_id, path, None)
        raise
    status = await _status(pkg_id)
    emit_event("info", f"Package {action}", f"{pkg_id}: {status}", source="packages")
    return {"ok": True, "package": pkg_id, "action": action, "status": status}


async def apply_settings(pkg_id: str, provided: Optional[dict], data_dir: Optional[str] = None) -> dict:
    """Store new settings for an installed package and recreate its service.

    The compose file is signed and fixed; the values reach it through the
    environment as `${VAR}`. A compose package is force-recreated so a changed
    value takes effect immediately (`restart` alone keeps the old environment).
    `data_dir` is `None` when the caller did not touch the folder, an empty
    string to go back to the default, and a path to move to it. Files are not
    moved: the service starts on the new folder with an empty data set.
    """
    check_pkg_id(pkg_id)
    record = packages_store.get_package(pkg_id)
    if not record:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    definitions = _settings_defs(record)
    if not definitions and not record.get("data"):
        raise PackageError("This package has no configurable settings", 400)
    values = validate_settings_values(
        definitions,
        provided,
        base=record.get("settings_values") or {},
    )
    current_dir = str(record.get("data_dir") or "") if record.get("data") else ""
    new_dir = current_dir
    if record.get("data") and data_dir is not None:
        # Re-submitting the folder the package already uses is not a new
        # choice; any other value must pass the ownership check (#173).
        unchanged = bool(current_dir) and str(data_dir or "").strip() == current_dir.strip()
        new_dir = str(validate_data_dir(pkg_id, data_dir, recorded=unchanged))
    if values == (record.get("settings_values") or {}) and new_dir == current_dir:
        return {"ok": True, "package": pkg_id, "changed": False, "recreated": False, "data_dir": new_dir or None}
    updated = {
        **record,
        "settings_values": values,
        "settings_updated_at": _now_iso(),
    }
    if record.get("data"):
        updated["data_dir"] = new_dir
    packages_store.replace_package(updated)
    if record.get("data"):
        await asyncio.to_thread(ensure_data_dir, Path(new_dir), record.get("data"), pkg_id)
    recreated = False
    path = compose_file(pkg_id)
    if _runtime(record) == "compose" and path is not None:
        await _compose(pkg_id, path, "up", "-d", "--force-recreate")
        recreated = True
    emit_event(
        "info",
        f"Package {record.get('name') or pkg_id} settings updated",
        "Service recreated with the new settings" if recreated else "Settings stored",
        source="packages",
    )
    logger.info(
        "Package %s: settings updated (%d field(s), data folder changed=%s, recreated=%s)",
        pkg_id,
        len(values),
        new_dir != current_dir,
        recreated,
    )
    return {"ok": True, "package": pkg_id, "changed": True, "recreated": recreated, "data_dir": new_dir or None}


def _write_record(
    manifest: dict, entry: dict, source: dict, settings: Optional[dict] = None, data_dir: Optional[Path] = None
) -> dict:
    record = {
        **manifest,
        "runtime": manifest.get("runtime") or "compose",
        "source": source.get("url", ""),
        "source_name": source.get("name", ""),
        "trust": source.get("trust", "unverified"),
        "key_id": source.get("key_id", ""),
        "manifest_url": entry.get("manifest_url", ""),
        "manifest_sha256": entry.get("manifest_sha256"),
        "installed_at": _now_iso(),
        "updated_at": _now_iso(),
        "settings_values": dict(settings or {}),
    }
    if manifest.get("data"):
        record["data_dir"] = str(data_dir or default_data_dir(record["id"]))
    return record


def _installable(manifest: dict) -> str:
    """Reject a manifest that conflicts with what is already installed."""
    if manifest.get("browser"):
        # Download-only extension packages (EPIC ethos-nas#604): the zip is for
        # the operator's browser, not for the NAS — there is nothing to deploy.
        raise PackageError(
            "Browser extension packages are download-only — download the zip from "
            "the 'Browser apps' tab; they cannot be installed on the NAS",
            400,
        )
    installed = {str(p.get("id")) for p in packages_store.load_installed()}
    for conflict_id in manifest.get("conflicts") or []:
        if conflict_id in installed:
            raise PackageError(
                f"Conflicts with installed package {conflict_id!r}; uninstall it first",
                409,
            )
    return ""


async def _ensure_requires(manifest: dict, job_id: str, seen: set[str] | None = None, depth: int = 0) -> None:
    """Install missing dependencies depth-first, before the package itself.

    Dependencies are installed inside the caller's job so the UI shows one
    operation; each one writes its own log lines and is rolled back by the
    normal install path if it fails.
    """
    seen = set(seen or ())
    requires = list(manifest.get("requires") or [])
    if not requires:
        return
    if depth > 5:
        raise PackageError("Dependency chain is too deep (max 5 levels)", 409)
    installed = {str(p.get("id")) for p in packages_store.load_installed()}
    for dep_id in requires:
        if dep_id == manifest.get("id"):
            raise PackageError(f"Package {dep_id!r} requires itself", 409)
        if dep_id in installed:
            continue
        if dep_id in seen:
            raise PackageError(f"Dependency cycle detected at {dep_id!r}", 409)
        entry = await package_repo.get_catalog_entry(dep_id)
        dep_manifest = await package_repo.fetch_manifest(entry)
        check_min_ethos_version(dep_manifest, APP_VERSION)
        _installable(dep_manifest)
        await _ensure_requires(dep_manifest, job_id, seen | {dep_id}, depth + 1)
        package_jobs.log(job_id, f"installing dependency {dep_id} v{dep_manifest['version']}")
        await install(entry, job_id)


async def _stage_package(entry: dict, job_id: str, manifest: Optional[dict] = None) -> tuple[dict, Path]:
    source = next((s for s in packages_store.load_sources() if s.get("url") == entry.get("source")), None)
    if not source:
        raise PackageError("Package source is no longer configured", 409)
    package_jobs.set_step(job_id, "verify")
    manifest = manifest or await package_repo.fetch_manifest(entry)
    check_min_ethos_version(manifest, APP_VERSION)
    pkg_id = manifest["id"]
    package_jobs.log(job_id, f"manifest verified for {pkg_id} v{manifest['version']}")

    staging = packages_store.STAGING_DIR / f"{pkg_id}-{int(time.time())}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    package_jobs.set_step(job_id, "download")
    compose = manifest.get("compose")
    files = manifest.get("files") or []
    total_units = len(files) + (1 if compose or manifest.get("compose_url") else 0)
    done_units = 0
    if compose:
        await asyncio.to_thread(
            package_repo.download_verified,
            compose["url"],
            staging / "docker-compose.yml",
            compose["sha256"],
        )
        done_units += 1
        package_jobs.set_step_progress(job_id, "download", done_units, total_units)
        package_jobs.log(job_id, "compose file verified")
    elif manifest.get("compose_url"):
        # Legacy v1 package from an unverified source: no checksum available.
        data = await asyncio.to_thread(
            package_repo.get_bytes,
            manifest["compose_url"],
            settings.PACKAGES_MAX_ARTIFACT_BYTES,
        )
        (staging / "docker-compose.yml").write_bytes(data)
        done_units += 1
        package_jobs.set_step_progress(job_id, "download", done_units, total_units)
        package_jobs.log(job_id, "legacy compose file downloaded (unverified)")

    for item in files:
        target = staging / item["path"]
        await asyncio.to_thread(package_repo.download_verified, item["url"], target, item["sha256"])
        try:
            target.chmod(int(item.get("mode") or 0o644))
        except OSError:
            logger.debug("Could not chmod %s", target, exc_info=True)
        done_units += 1
        package_jobs.set_step_progress(job_id, "download", done_units, total_units)
        package_jobs.log(job_id, f"file verified: {item['path']}")

    package_jobs.set_step(job_id, "policy")
    compose_path = staging / "docker-compose.yml"
    if compose_path.exists():
        compose_text = compose_path.read_text(encoding="utf-8")
        # Host resource caps are checked before deploy for both install and
        # update: a `cpus`/`mem_limit` pin above host capacity would otherwise
        # surface as a raw docker error at the start step (#353).
        _check_compose_resource_caps(compose_text, pkg_id)
        warnings = enforce_compose(
            compose_text,
            manifest.get("capabilities"),
            package_id=pkg_id,
            package_dir=staging,
        )
        for warning in warnings:
            package_jobs.log(job_id, f"warning: {warning}")
        package_jobs.log(job_id, "compose policy passed")
    elif manifest.get("runtime") == "venv":
        package_jobs.log(job_id, "no compose service; venv package service")
    else:
        package_jobs.log(job_id, "no compose service; package is files-only")

    python_cfg = manifest.get("python")
    if python_cfg:
        package_jobs.set_step(job_id, "wheels")
        await asyncio.to_thread(package_wheels.stage, staging, python_cfg, job_id)

    (staging / "ethos-package.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest, staging


async def install(
    entry: dict, job_id: str, provided_settings: Optional[dict] = None, data_dir: Optional[str] = None
) -> None:
    pkg_id = entry["id"]
    if packages_store.get_package(pkg_id):
        raise PackageError(f"Package {pkg_id!r} is already installed", 409)
    manifest = await package_repo.fetch_manifest(entry)
    check_min_ethos_version(manifest, APP_VERSION)
    _installable(manifest)
    # Reject bad values before a byte is downloaded; defaults apply for fields
    # the install form left untouched.
    provided_settings = validate_settings_values(_settings_defs(manifest), provided_settings)
    data_folder: Optional[Path] = None
    if manifest.get("data"):
        data_folder = validate_data_dir(pkg_id, data_dir)
    _preflight_disk(pkg_id)
    if manifest.get("compose") or manifest.get("compose_url"):
        # Every published compose port (not just ui/healthcheck) must be free
        # before a byte is downloaded — a collision would otherwise surface as
        # a raw docker bind error after deploy (#348).
        await _preflight_compose_ports(manifest, pkg_id)
    elif str(manifest.get("runtime") or "") != "venv":
        # A venv package re-maps a busy service port at start (#375), so a
        # collision must not fail the install before a byte is downloaded.
        # Native packages have no service process EthOS can move — keep the
        # hard check for those.
        _preflight_ports(manifest, pkg_id)
    package_jobs.set_step(job_id, "requires")
    await _ensure_requires(manifest, job_id)
    manifest, staging = await _stage_package(entry, job_id, manifest)
    # `system_requires` (e.g. docker, samba) is resolved here, before anything is
    # deployed: a missing host dependency would otherwise surface as an opaque
    # compose failure after the files were already moved into place.
    try:
        await asyncio.to_thread(system_deps.ensure, manifest.get("system_requires"), job_id, pkg_id)
    except PackageError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    target = packages_store.package_dir(pkg_id)
    package_jobs.set_step(job_id, "deploy")
    if target.exists():
        # A previous install may have rolled back without removing its files
        # (root-owned entries survive `rmtree` as the service user). Reclaim the
        # directory instead of refusing to install forever.
        # Containers that still bind-mount inside the directory keep dockerd
        # re-creating it (as root) and make the rename fail with EBUSY — stop
        # them first so the reclaim can proceed (#519).
        holders = await asyncio.to_thread(_container_holders, target)
        if holders:
            package_jobs.log(job_id, f"stopping containers that still use {target}: {', '.join(holders)}")
            stuck = await asyncio.to_thread(_stop_containers, holders)
            if stuck:
                logger.warning("Package %s: could not stop containers %s", pkg_id, ", ".join(stuck))
        if not _discard_dir(target, "stale"):
            shutil.rmtree(staging, ignore_errors=True)
            detail = f"Stale package directory for {pkg_id} cannot be moved aside; remove {target} on the NAS and retry"
            if holders:
                detail += f" — containers still referencing it: {', '.join(holders)}"
            raise PackageError(detail, 409)
        package_jobs.log(job_id, "warning: reclaimed a stale package directory")
    packages_store.APPS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staging), str(target))

    source = next((s for s in packages_store.load_sources() if s.get("url") == entry.get("source")), {})
    record = _write_record(manifest, entry, source, provided_settings, data_folder)
    compose_path = compose_file(pkg_id)
    if compose_path:
        plan = _port_plan(pkg_id, manifest, target)
        record = _apply_port_plan(record, plan)
        if plan.get("remap"):
            package_jobs.log(
                job_id,
                f"host port {next(iter(plan['remap']))} is busy — publishing on {plan['ui']} instead",
            )
        # Hardware passthrough (capabilities `dri`/`nvidia`) lives in the same
        # generated override: a GPU-less host simply gets no devices.
        _, gpu_state = _write_overrides(pkg_id, record, target, plan.get("mapping") or {})
        for line in package_gpu.log_lines(manifest, gpu_state):
            package_jobs.log(job_id, line)
        if gpu_state:
            record["gpu"] = gpu_state
    if data_folder is not None:
        await asyncio.to_thread(ensure_data_dir, data_folder, manifest.get("data"), pkg_id)
        package_jobs.log(job_id, f"data folder ready: {data_folder}")
    packages_store.add_package(record)
    package_jobs.log(job_id, "files deployed")

    if compose_path:
        try:
            await _compose_pull(pkg_id, compose_path, job_id)
        except PackageError:
            await _cleanup_failed_containers(pkg_id, compose_path, job_id)
            packages_store.remove_package(pkg_id)
            _discard_dir(target, "failed")
            raise
        package_jobs.set_step(job_id, "start")
        try:
            await _compose(pkg_id, compose_path, "up", "-d")
        except PackageError as exc:
            await _cleanup_failed_containers(pkg_id, compose_path, job_id)
            packages_store.remove_package(pkg_id)
            _discard_dir(target, "failed")
            raise PackageError(f"Service failed to start: {exc.detail}", exc.status) from exc
        package_jobs.log(job_id, "service started")
    elif _runtime(record) == "venv":
        # The venv must be created in its final location: pip writes absolute
        # paths and shebangs, so a venv built in staging would break on move.
        try:
            package_jobs.set_step(job_id, "venv")
            await package_runtime.build(target, record, job_id)
            package_jobs.set_step(job_id, "start")
            await package_runtime.start(pkg_id, record, job_id)
        except PackageError as exc:
            await package_runtime.stop(pkg_id)
            packages_store.remove_package(pkg_id)
            shutil.rmtree(target, ignore_errors=True)
            raise PackageError(f"Service failed to start: {exc.detail}", exc.status) from exc
        package_jobs.log(job_id, "package service started")

    package_jobs.set_step(job_id, "done", "done")
    emit_event(
        "success",
        f"Package {manifest['name']} installed",
        f"v{manifest['version']} from {source.get('name') or source.get('url', '')}",
        source="packages",
    )


def _apply_venv_remap(pkg_id: str, record: dict, previous: Optional[dict], job_id: str) -> dict:
    """Sticky service-port remap for a venv update (#375).

    When the new manifest declares a port that is busy again, the service goes
    back to the port the user already opened (``previous.to``) instead of moving
    once more; ``plan_service_port`` raises 409 only when no free port exists,
    which the caller's rollback path handles.
    """
    new_port, remap = package_runtime.plan_service_port(pkg_id, record, previous=previous)
    if not remap:
        return record
    record = {
        **record,
        "python": {**(record.get("python") or {}), "port": new_port},
        "port_remap": remap,
    }
    packages_store.replace_package(record)
    package_jobs.log(job_id, f"host port {remap['from']} is busy — service will start on {new_port} instead")
    return record


async def update(pkg_id: str, job_id: str) -> None:
    check_pkg_id(pkg_id)
    old = packages_store.get_package(pkg_id)
    if not old:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    entry = await package_repo.get_catalog_entry(pkg_id, force=True)
    if not version_gt(str(entry.get("version", "")), str(old.get("version", ""))):
        raise PackageError(f"Already up to date (v{old.get('version')})", 400)
    manifest = await package_repo.fetch_manifest(entry)
    check_min_ethos_version(manifest, APP_VERSION)
    _installable(manifest)
    _preflight_disk(pkg_id)
    if manifest.get("compose") or manifest.get("compose_url"):
        # Same guard as install (#348): every published port of the *new*
        # compose must be free before the download/deploy burns hours of work —
        # a collision would otherwise die at `up` with a raw docker bind error
        # after the directory was already swapped (#363). Ports the existing
        # override remaps are skipped: the override publishes the remapped one.
        await _preflight_compose_ports(
            manifest,
            pkg_id,
            extra_skip=set(_recorded_mapping(old)),
            allow_own=compose_file(pkg_id) is not None,
        )
    package_jobs.set_step(job_id, "requires")
    await _ensure_requires(manifest, job_id)
    manifest, staging = await _stage_package(entry, job_id, manifest)
    try:
        await asyncio.to_thread(system_deps.ensure, manifest.get("system_requires"), job_id, pkg_id)
    except PackageError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    target = packages_store.package_dir(pkg_id)
    backup = packages_store.BACKUP_DIR / f"{pkg_id}-{int(time.time())}"
    backup.parent.mkdir(parents=True, exist_ok=True)

    package_jobs.set_step(job_id, "backup")
    if _runtime(old) == "venv":
        await package_runtime.stop(pkg_id)
    old_path = compose_file(pkg_id)
    if old_path:
        await _compose(pkg_id, old_path, "down")
    # Pre-update restore point (ethos-packages#244): snapshot the old version's
    # config/compose before the directory swap so the Backup Manager UI can roll
    # back later. A failed snapshot aborts the update — never swap without one.
    await asyncio.to_thread(package_preupdate.create_point, pkg_id, old, target)
    package_jobs.log(job_id, f"pre-update point saved (v{old.get('version')})")
    if target.exists():
        shutil.move(str(target), str(backup))
    shutil.move(str(staging), str(target))
    source = next((s for s in packages_store.load_sources() if s.get("url") == entry.get("source")), {})
    # Keep the user's settings across an update; a new manifest may add or drop
    # fields, so only declared keys survive and defaults fill the gaps.
    preserved = validate_settings_values(
        _settings_defs(manifest),
        None,
        base=(old or {}).get("settings_values") or {},
        enforce_required=False,
    )
    data_folder: Optional[Path] = None
    if manifest.get("data"):
        # A folder chosen before the update stays in use; a stored path that is
        # no longer allowed falls back to the default instead of failing.
        try:
            # Recorded folder: keep the path safety checks, skip the ownership
            # gate so a legacy install updates instead of failing (#173).
            data_folder = validate_data_dir(pkg_id, old.get("data_dir"), recorded=True)
        except PackageError:
            logger.warning(
                "Stored data folder for %s is not allowed any more; using the default", pkg_id, exc_info=True
            )
            data_folder = default_data_dir(pkg_id)
    record = _write_record(manifest, entry, source, preserved, data_folder)
    compose_path = compose_file(pkg_id)
    if compose_path:
        plan = _port_plan(pkg_id, manifest, target, previous=old.get("port_remap"))
        record = _apply_port_plan(record, plan)
        if plan.get("remap"):
            package_jobs.log(
                job_id,
                f"host port {next(iter(plan['remap']))} is busy — publishing on {plan['ui']} instead",
            )
        _, gpu_state = _write_overrides(pkg_id, record, target, plan.get("mapping") or {})
        for line in package_gpu.log_lines(manifest, gpu_state):
            package_jobs.log(job_id, line)
        if gpu_state:
            record["gpu"] = gpu_state
    if data_folder is not None:
        await asyncio.to_thread(ensure_data_dir, data_folder, manifest.get("data"), pkg_id)
        package_jobs.log(job_id, f"data folder ready: {data_folder}")
    packages_store.replace_package(record)
    package_jobs.log(job_id, f"deployed v{manifest['version']}")

    try:
        if compose_path:
            await _compose_pull(pkg_id, compose_path, job_id)
            package_jobs.set_step(job_id, "start")
            await _compose(pkg_id, compose_path, "up", "-d")
        elif _runtime(record) == "venv":
            record = _apply_venv_remap(pkg_id, record, old.get("port_remap"), job_id)
            package_jobs.set_step(job_id, "venv")
            await package_runtime.build(target, record, job_id)
            package_jobs.set_step(job_id, "start")
            await package_runtime.start(pkg_id, record, job_id)
    except PackageError as exc:
        logger.error("Update %s failed; rolling back: %s", pkg_id, exc.detail)
        await package_runtime.stop(pkg_id)
        if compose_path is not None:
            # Best-effort before the backup goes back (#363): containers from
            # the failed attempt would otherwise stay on the host and block the
            # retry after the conflicting port is freed.
            await _cleanup_failed_containers(pkg_id, compose_path, job_id)
        _discard_dir(target, "failed")
        if backup.exists():
            shutil.move(str(backup), str(target))
        packages_store.replace_package(old)
        rollback_error: Optional[str] = None
        if _runtime(old) == "venv":
            try:
                await package_runtime.start(pkg_id, old)
            except PackageError as rollback_exc:
                logger.error("Rollback start failed for %s: %s", pkg_id, rollback_exc.detail)
                rollback_error = rollback_exc.detail
        elif compose_file(pkg_id):
            rollback_path = compose_file(pkg_id)
            if rollback_path is not None:
                try:
                    await _compose(pkg_id, rollback_path, "up", "-d")
                except PackageError as rollback_exc:
                    logger.error("Rollback start failed for %s: %s", pkg_id, rollback_exc.detail)
                    rollback_error = rollback_exc.detail
        if rollback_error:
            # The files are back but the service is not running — never report
            # that as a plain restore (#363). The live `docker compose ps`
            # probe stays the source of truth for the package status.
            raise PackageError(
                f"Update failed and the previous version did not start either: {exc.detail} "
                f"(rollback error: {rollback_error}). The old files are restored but the service "
                f"is down — free the conflicting port and start {pkg_id} again.",
                exc.status,
            ) from exc
        raise PackageError(f"Update failed; previous version restored: {exc.detail}", exc.status) from exc

    shutil.rmtree(backup, ignore_errors=True)
    package_jobs.set_step(job_id, "done", "done")
    emit_event(
        "success",
        f"Package {manifest['name']} updated",
        f"v{old.get('version')} → v{manifest['version']}",
        source="packages",
    )


async def rollback_to_point(pkg_id: str, point_name: str, job_id: str) -> dict:
    """Restore a package from a pre-update point (ethos-packages#244).

    Stops the running version, puts the snapshotted app directory and record
    back, then starts the restored version. A failed start restores the
    previous version instead of leaving the package down — same semantics as
    the automatic update rollback (#363).
    """
    check_pkg_id(pkg_id)
    current = packages_store.get_package(pkg_id)
    if not current:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    point = package_preupdate.load_point(pkg_id, point_name)
    record = point["record"]
    package_jobs.set_step(job_id, "stop")
    if _runtime(current) == "venv":
        await package_runtime.stop(pkg_id)
    current_compose = compose_file(pkg_id)
    if current_compose:
        await _compose(pkg_id, current_compose, "down")
    target = packages_store.package_dir(pkg_id)
    tmp = packages_store.BACKUP_DIR / f"{pkg_id}-rollback-{int(time.time())}"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    package_jobs.set_step(job_id, "restore")
    if target.exists():
        try:
            shutil.move(str(target), str(tmp))
        except OSError as exc:
            logger.error("Could not move the current %s directory aside for rollback: %s", pkg_id, exc, exc_info=True)
            raise PackageError(f"Could not prepare the rollback for {pkg_id!r}: {exc}", 500) from exc
    try:
        # Plain copy (not hardlinks): the restored directory may later have its
        # override file rewritten in place (_refresh_gpu_override).
        await asyncio.to_thread(shutil.copytree, point["app_dir"], str(target))
    except OSError as exc:
        logger.error("Could not restore pre-update point files for %s: %s", pkg_id, exc, exc_info=True)
        if tmp.exists():
            shutil.move(str(tmp), str(target))
        raise PackageError(f"Could not restore the pre-update point files for {pkg_id!r}", 500) from exc
    packages_store.replace_package(record)
    package_jobs.set_step(job_id, "start")
    try:
        restored_compose = compose_file(pkg_id)
        if restored_compose:
            await _compose(pkg_id, restored_compose, "up", "-d")
        elif _runtime(record) == "venv":
            await package_runtime.start(pkg_id, record, job_id)
    except PackageError as exc:
        logger.error("Rollback %s → %s failed to start: %s", pkg_id, point_name, exc.detail, exc_info=True)
        _discard_dir(target, "failed-rollback")
        if tmp.exists():
            shutil.move(str(tmp), str(target))
        packages_store.replace_package(current)
        restart_error = ""
        try:
            back_compose = compose_file(pkg_id)
            if back_compose:
                await _compose(pkg_id, back_compose, "up", "-d")
            elif _runtime(current) == "venv":
                await package_runtime.start(pkg_id, current, job_id)
        except PackageError as restart_exc:
            logger.error("Rollback restart of the previous version failed: %s", restart_exc.detail, exc_info=True)
            restart_error = f" Previous-version restart also failed: {restart_exc.detail}"
        raise PackageError(
            f"Rollback to {point_name} failed and the previous version is back in place.{restart_error}",
            exc.status,
        ) from exc
    try:
        shutil.rmtree(tmp, ignore_errors=True)
    except OSError:
        logger.warning("Could not remove the temporary rollback backup %s", tmp, exc_info=True)
    package_jobs.set_step(job_id, "done", "done")
    emit_event(
        "success",
        f"Package {record.get('name') or pkg_id} rolled back",
        f"restored v{record.get('version')} from pre-update point {point_name}",
        source="packages",
    )
    return {"pkg_id": pkg_id, "point": point_name, "version": record.get("version")}


async def uninstall(
    pkg_id: str, job_id: str, remove_volumes: bool = False, remove_images: bool = False, remove_data: bool = False
) -> None:
    """Tear the package down.

    ``remove_volumes`` deletes the named volumes declared by the package's
    compose file; ``remove_images`` deletes the images it referenced, but only
    those no container uses any more; ``remove_data`` deletes
    ``<DATA_DIR>/packages/data/<id>``, the state every runtime keeps across a
    reinstall, plus the core state a UI-only package owns (Cameras keeps its
    cameras in `surveillance.json`). All three default to off: package state
    (scan logs, certificates, settings) is normally worth keeping.
    """
    check_pkg_id(pkg_id)
    record = packages_store.get_package(pkg_id)
    if not record:
        raise PackageError(f"Package {pkg_id!r} not found", 404)
    dependents = [
        str(p.get("id"))
        for p in packages_store.load_installed()
        if pkg_id in (p.get("requires") or []) and p.get("id") != pkg_id
    ]
    if dependents:
        raise PackageError(
            f"Package {pkg_id!r} is required by {', '.join(dependents)}; uninstall those first",
            409,
        )
    path = compose_file(pkg_id)
    package_jobs.set_step(job_id, "stop")
    if _runtime(record) == "venv":
        await package_runtime.stop(pkg_id)
    if path:
        # The compose file must outlive `down` for the image discovery below.
        await _compose(pkg_id, path, "down", *(["--volumes"] if remove_volumes else []))
    if remove_images and path:
        package_jobs.set_step(job_id, "images")
        removable, shared = await package_cleanup.plan(path, pkg_id)
        for entry in shared:
            owners = ", ".join(str(o.get("container") or "?") for o in entry.get("in_use_by") or [])
            package_jobs.log(job_id, f"Keeping image {entry['ref']} — in use by {owners}")
        for result in await package_cleanup.remove_images(removable):
            suffix = f": {result['detail']}" if result.get("detail") else ""
            package_jobs.log(job_id, f"{'Removed' if result['ok'] else 'Kept'} image {result['ref']}{suffix}")
    # Host software goes with the last package that needed it (refcounted). This
    # runs while the record still exists — release() excludes this id itself.
    package_jobs.set_step(job_id, "sysdeps")
    await asyncio.to_thread(system_deps.release, pkg_id, job_id)
    package_jobs.set_step(job_id, "cleanup")
    packages_store.remove_package(pkg_id)
    # Clean desktop layouts for all users — remove ghost cells for uninstalled package
    try:
        layout_file = settings.DATA_DIR / "desktop_layouts.json"
        store = json_store.get(layout_file, mode=0o660)
        data = store.load()
        if isinstance(data, dict):
            pkg_layout_id = f"pkg-{pkg_id}"
            changed = False
            for user, layout in list(data.items()):
                if not isinstance(layout, dict):
                    continue
                modified = False
                for key in ("order", "visible", "favorites", "drawer_order", "hidden"):
                    lst = layout.get(key)
                    if isinstance(lst, list) and pkg_layout_id in lst:
                        new_lst = [x for x in lst if x != pkg_layout_id]
                        if len(new_lst) != len(lst):
                            layout[key] = new_lst
                            modified = True
                pos = layout.get("positions")
                if isinstance(pos, dict) and pkg_layout_id in pos:
                    del pos[pkg_layout_id]
                    modified = True
                if modified:
                    changed = True
            if changed:
                store.save(data)
                logger.info("Cleaned desktop layouts for uninstalled package %s", pkg_id)
    except Exception:
        logger.exception("Failed to clean desktop layouts for package %s", pkg_id)
    target = packages_store.package_dir(pkg_id)
    if target.exists():
        _discard_dir(target, "uninstall")
    if remove_data:
        package_jobs.set_step(job_id, "data")
        state_dir = packages_store.data_dir(pkg_id)
        if record.get("data") and record.get("data_dir"):
            # A package can keep its data outside the default tree; re-validate
            # before deleting anything so a corrupt record cannot point at /
            # or a shared root. A recorded path is NOT proof the files belong
            # to the package — ownership is checked below (#173).
            try:
                state_dir = validate_data_dir(pkg_id, str(record["data_dir"]), recorded=True)
            except PackageError:
                logger.warning("Kept data folder %s for %s: path is no longer allowed", record.get("data_dir"), pkg_id)
        if not _data_folder_deletable(state_dir, pkg_id):
            # The 2026-12-18 DLNA incident: this branch is the fix. A folder
            # without this package's marker (and not empty / not the EthOS
            # default tree) may hold the admin's own files — keep it and say so.
            owner = _read_data_marker(state_dir)
            detail = (
                f"it belongs to package {owner!r}, not this one"
                if owner
                else "it contains files that no EthOS package created"
            )
            package_jobs.log(job_id, f"warning: kept data folder {state_dir} — {detail}")
            logger.warning("Kept data folder %s for %s: no ownership marker (%s)", state_dir, pkg_id, detail)
        else:
            freed = packages_store.dir_size(state_dir)
            # Tolerant delete (#358): report each kept path instead of failing.
            leftovers = packages_store.remove_tree_tolerant(state_dir)
            if leftovers:
                for item in leftovers:
                    package_jobs.log(job_id, f"warning: kept {item['path']} — {item['error']}")
                logger.warning("Package data for %s was only partly deleted: %d path(s) kept", pkg_id, len(leftovers))
            else:
                package_jobs.log(job_id, f"deleted {freed} bytes of package data")
        # A UI-only package (Cameras) keeps its configuration in the core, not
        # under packages/data/<id>; without this the engine kept restarting
        # pipelines for a package that no longer exists.
        core = package_state.purge(pkg_id)
        if core:
            if core["errors"]:
                package_jobs.log(
                    job_id, f"warning: could not delete {len(core['errors'])} core state path(s) for {pkg_id}"
                )
                logger.warning("Core state for %s was only partly deleted: %s", pkg_id, core["errors"])
            else:
                package_jobs.log(job_id, f"deleted {core['size_bytes']} bytes of {core['label']}")
    package_jobs.set_step(job_id, "done", "done")
    kept = [] if remove_data else ["app data"]
    if not remove_volumes:
        kept.append("volume data")
    summary = "all package data deleted" if not kept else f"kept {' and '.join(kept)}"
    emit_event(
        "info",
        f"Package {record.get('name', pkg_id)} uninstalled",
        f"v{record.get('version', '')} · {summary}",
        source="packages",
    )
