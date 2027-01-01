"""EthOS NAS — Docker Unified Router (Containers + Images + Volumes + Compose)

Thin HTTP layer: validation, Docker client acquisition and error mapping. The
Docker SDK helpers live in ``services/docker_ops.py``, compose project
management in ``services/compose_service.py`` and engine provisioning in
``services/docker_host.py`` (P2-08 split).

REST:
- GET/POST/DELETE  /api/containers…            — container lifecycle
- GET/POST/DELETE  /api/images…, /api/volumes… — image & volume management
- GET/POST         /api/compose/projects…      — compose project up/down/destroy
- GET/POST         /api/docker/engine…         — Docker Engine status/install (job)
"""

import asyncio
import logging
import re
from typing import Optional

# pyright: reportMissingImports=false
# docker-py ships no inline types; types-docker is a dev dependency and pyright's
# stub resolution still reports every docker.<attr> access as unknown. Scoped here
# so the rest of the file stays type-checked.
# pyright: reportAttributeAccessIssue=false
import docker
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.models import ContainerActionRequest
from backend.routers.auth import require_admin
from backend.services import compose_service, docker_host, docker_ops, package_jobs
from backend.services.notifications_service import emit_event
from backend.services.package_schema import PackageError

logger = logging.getLogger("ethos-nas.routers.docker")
router = APIRouter()

_docker_client: Optional[docker.DockerClient] = None
_VALID_ACTIONS = {"start", "stop", "restart"}
_VALID_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-]{0,62}$")
_VALID_ID = re.compile(r"^[a-zA-Z0-9:._\-]{3,130}$")

# Practical subset of the distribution/reference grammar:
# [domain[:port]/]component[/component...][:tag][@sha256:<digest>]
_IMAGE_REF_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._\-]*(?::\d{1,5})?"
    r"(?:/[A-Za-z0-9._\-]+)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._\-]{0,127})?"
    r"(?:@sha256:[a-f0-9]{64})?$"
)


class PullRequest(BaseModel):
    image: str
    model_config = {"extra": "forbid"}


class ComposeActionRequest(BaseModel):
    action: str
    model_config = {"extra": "forbid"}


class NetworkCreateRequest(BaseModel):
    name: str
    driver: Optional[str] = "bridge"
    model_config = {"extra": "forbid"}


def _get_docker() -> docker.DockerClient:
    """Return a lazy-initialised Docker SDK client."""
    global _docker_client
    if _docker_client is None:
        try:
            client = docker.from_env()
            client.ping()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Docker daemon unreachable: {exc}") from exc
        _docker_client = client
        logger.info("Docker client initialised")
    return _docker_client


# ── Engine / host provisioning ───────────────────────────────────────────────
# Docker Engine installation needs root, so it goes through the privileged
# helper installed by setup_scripts/setup_service.sh (services/docker_host).

_ENGINE_JOB_OWNER = "system:docker"


@router.get("/docker/engine", dependencies=[Depends(require_admin)])
async def docker_engine_status() -> dict:
    """Host Docker Engine status: installed, reachable, Compose plugin, group access."""
    return await asyncio.to_thread(docker_host.engine_status)


@router.post("/docker/engine/install", dependencies=[Depends(require_admin)])
async def docker_engine_install() -> dict:
    """Install Docker Engine + Compose v2 from Docker's official apt repository."""
    status = await asyncio.to_thread(docker_host.engine_status)
    if status["daemon"]:
        return {"ok": True, "status": "already_running", "engine": status}
    if not status["helper"]:
        raise HTTPException(
            status_code=503,
            detail=(
                "Docker installer helper is not installed on this host — run "
                "`sudo bash setup_scripts/setup_service.sh` on the NAS, then retry"
            ),
        )
    if not status["install_supported"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "Automatic Docker installation is supported on Ubuntu and Debian only "
                f"(this host reports {(status.get('os') or {}).get('id') or 'an unknown distribution'})"
            ),
        )
    if status["conflict"]:
        raise HTTPException(status_code=409, detail=status["conflict"])

    try:
        job = package_jobs.create("docker-install", _ENGINE_JOB_OWNER)
    except PackageError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc

    async def _work(job_id: str) -> None:
        await asyncio.to_thread(docker_host.install_docker, job_id)

    if not package_jobs.start(job, _work):
        raise HTTPException(status_code=503, detail="Server is shutting down — try again in a moment")
    emit_event(
        "info",
        "Docker Engine installation started",
        "Installing from the official Docker apt repository",
        source="docker",
    )
    return {"job_id": job["id"]}


@router.get("/docker/engine/jobs/{job_id}", dependencies=[Depends(require_admin)])
async def docker_engine_job(job_id: str) -> dict:
    """Poll an engine installation job (same shape as a package job)."""
    job = package_jobs.get(job_id)
    if not job or job.get("package_id") != _ENGINE_JOB_OWNER:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


# ── Containers ────────────────────────────────────────────────────────────────


@router.get("/containers", dependencies=[Depends(require_admin)])
async def list_containers(limit: int = Query(0, ge=0, le=5000), offset: int = Query(0, ge=0)) -> dict:
    """List Docker containers (running and stopped), paginated."""
    try:
        client = _get_docker()
        containers = await asyncio.to_thread(client.containers.list, all=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list containers: %s", exc)
        raise HTTPException(status_code=503, detail=f"Failed to list containers: {exc}") from exc

    items = [docker_ops.container_dict(c) for c in containers]
    # Running first, then alphabetical — matches how people scan a container list.
    items.sort(key=lambda x: (x["status"] != "running", x["name"].lower()))
    running = sum(1 for c in items if c["status"] == "running")
    total = len(items)
    window = items[offset : offset + limit] if limit else items[offset:]
    return {"containers": window, "total_count": total, "running_count": running, "limit": limit, "offset": offset}


@router.post("/containers/{name}/action", dependencies=[Depends(require_admin)])
async def container_action(name: str, body: ContainerActionRequest) -> dict:
    """Perform start / stop / restart on a named container."""
    if not _VALID_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid container name")
    if body.action not in _VALID_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid action. Allowed: {_VALID_ACTIONS}")

    client = _get_docker()
    try:
        container = await asyncio.to_thread(client.containers.get, name)
        action_fn = getattr(container, body.action)
        await asyncio.to_thread(action_fn)
        # `start` reports success even when the process dies a second later
        # (bad config, port already bound, detached network). Verify, so the UI
        # can show the real reason instead of a false "started".
        if body.action in {"start", "restart"}:
            failure = await asyncio.to_thread(docker_ops.verify_running, container)
            if failure:
                raise HTTPException(status_code=409, detail=failure)
        emit_event("info", f"Container {body.action}", name, source="docker")
        return {"ok": True, "container": name, "action": body.action}
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail=f"Container '{name}' not found") from None
    except docker.errors.APIError as exc:
        if getattr(exc, "response", None) is not None and exc.response.status_code == 409:
            raise HTTPException(
                status_code=409,
                detail="Container is in a transitional state — try again in a moment",
            ) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.delete("/containers/{name}", dependencies=[Depends(require_admin)])
async def remove_container(name: str, force: bool = False) -> dict:
    """Remove a container. Pass ?force=true to remove a running one."""
    if not _VALID_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid container name")

    client = _get_docker()
    try:
        container = await asyncio.to_thread(client.containers.get, name)
        await asyncio.to_thread(container.remove, force=force)
        emit_event("warning", "Container removed", name, source="docker")
        return {"ok": True, "container": name}
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail=f"Container '{name}' not found") from None
    except docker.errors.APIError as exc:
        if getattr(exc, "response", None) is not None and exc.response.status_code == 409:
            raise HTTPException(
                status_code=409,
                detail="Container is running — stop it first or use force remove",
            ) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── Images ────────────────────────────────────────────────────────────────────


@router.get("/images", dependencies=[Depends(require_admin)])
async def list_images() -> dict:
    """List all local Docker images."""
    try:
        client = _get_docker()
        images = await asyncio.to_thread(client.images.list, all=True)
        containers = await asyncio.to_thread(client.containers.list, all=True)
        # Full image IDs currently referenced by any container (no extra API calls).
        used_ids = {c.attrs.get("Image", "") for c in containers}
        items = [docker_ops.image_dict(img, used_ids) for img in images]
        total_size = sum(i["size"]["raw"] or 0 for i in items)
        return {"images": items, "total_count": len(items), "total_size_bytes": total_size}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list images: %s", exc)
        raise HTTPException(status_code=503, detail=f"Failed to list images: {exc}") from exc


@router.delete("/images/{image_id}", dependencies=[Depends(require_admin)])
async def delete_image(image_id: str) -> dict:
    """Remove a Docker image by ID or tag."""
    if not _VALID_ID.match(image_id):
        raise HTTPException(status_code=400, detail="Invalid image ID")
    try:
        client = _get_docker()
        await asyncio.to_thread(client.images.remove, image_id)
        return {"ok": True, "image_id": image_id}
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail=f"Image '{image_id}' not found") from None
    except docker.errors.APIError as exc:
        if getattr(exc, "response", None) is not None and exc.response.status_code == 409:
            raise HTTPException(
                status_code=409,
                detail="Image is in use by one or more containers — remove them first",
            ) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/images/pull", dependencies=[Depends(require_admin)])
async def pull_image(req: PullRequest) -> dict:
    """Pull a Docker image from registry."""
    if not req.image or not req.image.strip():
        raise HTTPException(status_code=400, detail="Image name is required")

    name = req.image.strip()

    # Accept full references (nginx, bitnami/redis:7.2, lscr.io/linuxserver/radarr:v5,
    # localhost:5000/team/app@sha256:<digest>); reject traversal/garbage early.
    # docker-py performs the final validation against the registry.
    if ".." in name or not (3 <= len(name) <= 255) or not _IMAGE_REF_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid image reference: {name!r} (expected e.g. 'nginx' or 'bitnami/redis:latest')",
        )

    try:
        client = _get_docker()
        logger.info("Pulling image: %s", name)
        status = await asyncio.to_thread(docker_ops.pull_with_status, client, name)
        emit_event("success", "Image pulled", f"{name} — {status.replace('_', ' ')}", source="docker")
        return {"ok": True, "image": name, "status": status}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Pull failed: {exc}") from exc


@router.post("/images/prune", dependencies=[Depends(require_admin)])
async def prune_images() -> dict:
    """Remove all unused Docker images (dangling and unreferenced) using native prune API."""
    try:
        client = _get_docker()

        # filters={"dangling": ["false"]} is what `docker image prune -a` sends:
        # it removes every image not referenced by any container (running or
        # exited), not just dangling/untagged ones. The old params={"all": 1} was
        # not a valid Engine API query param and was silently ignored, so only
        # dangling images were ever pruned.
        result = await asyncio.to_thread(docker_ops.engine_prune_all, client, "/images/prune", {"dangling": ["false"]})
        deleted_count, freed_bytes = docker_ops.summarize_image_prune(result)

        return {
            "ok": True,
            "deleted_count": deleted_count,
            "freed_bytes": freed_bytes,
            "message": f"Removed {deleted_count} unused image{'s' if deleted_count != 1 else ''} ({docker_ops.fmt_bytes(freed_bytes)} freed)",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Prune failed: {exc}") from exc


# ── Volumes ───────────────────────────────────────────────────────────────────


@router.get("/volumes", dependencies=[Depends(require_admin)])
async def list_volumes() -> dict:
    """List all Docker volumes with orphan detection."""
    try:
        client = _get_docker()
        volumes = await asyncio.to_thread(client.volumes.list)
        containers = await asyncio.to_thread(client.containers.list, all=True)

        # Map volume name -> holders (any container, running or exited — the
        # daemon keeps a reference until the container itself is removed).
        holders: dict[str, list[dict]] = {}
        for c in containers:
            for mount in c.attrs.get("Mounts", []):
                if mount.get("Type") == "volume" and mount.get("Name"):
                    holders.setdefault(mount["Name"], []).append({"name": c.name, "running": c.status == "running"})

        items = [docker_ops.volume_dict(v, holders) for v in volumes]
        orphaned = sum(1 for v in items if v["is_orphaned"])
        return {"volumes": items, "total_count": len(items), "orphaned_count": orphaned}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Failed to list volumes: {exc}") from exc


@router.post("/volumes/prune", dependencies=[Depends(require_admin)])
async def prune_volumes() -> dict:
    """Remove all unused volumes (named + anonymous) via the native prune API.

    Volumes still referenced by any container — including exited ones — are
    left untouched; remove those containers first.
    """
    try:
        client = _get_docker()
        # filters={"all": ["true"]} is what `docker volume prune -a` sends: it
        # includes named volumes, not just anonymous ones. The old params={"all": 1}
        # was not a valid Engine API query param and was silently ignored.
        result = await asyncio.to_thread(docker_ops.engine_prune_all, client, "/volumes/prune", {"all": ["true"]})

        deleted: dict | list = result.get("VolumesDeleted") or []
        names = list(deleted.keys()) if isinstance(deleted, dict) else [str(x) for x in deleted]
        freed_bytes = int(result.get("SpaceReclaimed") or 0)
        if not freed_bytes and isinstance(deleted, dict):
            freed_bytes = sum(int(s or 0) for s in deleted.values())

        return {
            "ok": True,
            "deleted_count": len(names),
            "freed_bytes": freed_bytes,
            "message": f"Removed {len(names)} unused volume{'s' if len(names) != 1 else ''} ({docker_ops.fmt_bytes(freed_bytes)} freed)",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Prune failed: {exc}") from exc


@router.delete("/volumes/{name}", dependencies=[Depends(require_admin)])
async def delete_volume(name: str) -> dict:
    """Remove a Docker volume by name."""
    if not _VALID_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid volume name")
    try:
        client = _get_docker()
        volume = await asyncio.to_thread(client.volumes.get, name)
        await asyncio.to_thread(volume.remove)
        return {"ok": True, "name": name}
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail=f"Volume '{name}' not found") from None
    except docker.errors.APIError as exc:
        if getattr(exc, "response", None) is not None and exc.response.status_code == 409:
            raise HTTPException(
                status_code=409,
                detail="Volume is in use by a container — remove the container first",
            ) from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── Compose projects ──────────────────────────────────────────────────────────
# Registry + command logic lives in services/compose_service.py; the endpoints
# below only validate, fetch containers and map errors.


@router.get("/compose/projects", dependencies=[Depends(require_admin)])
async def list_compose_projects() -> dict:
    """List docker-compose projects: live ones plus remembered (stopped) locations."""
    try:
        client = _get_docker()
        containers = await asyncio.to_thread(client.containers.list, all=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list containers: %s", exc)
        raise HTTPException(status_code=503, detail=f"Failed to list containers: {exc}") from exc

    return await asyncio.to_thread(compose_service.list_projects, containers)


@router.post("/compose/projects/{name}/action", dependencies=[Depends(require_admin)])
async def compose_project_action(name: str, body: ComposeActionRequest) -> dict:
    """Run `docker compose` for a project: up (-d), down, or destroy (down --volumes)."""
    if not compose_service.VALID_PROJECT.match(name):
        raise HTTPException(status_code=400, detail="Invalid project name")
    if body.action not in compose_service.ACTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid action. Allowed: {sorted(compose_service.ACTIONS)}")

    try:
        client = _get_docker()
        containers = await asyncio.to_thread(client.containers.list, all=True)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list containers: %s", exc)
        raise HTTPException(status_code=503, detail=f"Failed to list containers: {exc}") from exc

    return await asyncio.to_thread(compose_service.run_project_action, client, name, body.action, containers)


# ── Networks ───────────────────────────────────────────────────────────────


@router.get("/networks", dependencies=[Depends(require_admin)])
async def list_networks() -> dict:
    """List Docker networks with container attachments."""
    try:
        client = _get_docker()
        networks = await asyncio.to_thread(client.networks.list)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to list networks: %s", exc, exc_info=True)
        raise HTTPException(status_code=503, detail=f"Failed to list networks: {exc}") from exc

    items = [docker_ops.network_dict(n) for n in networks]
    return {"networks": items, "total_count": len(items)}


@router.post("/networks", dependencies=[Depends(require_admin)])
async def create_network(body: NetworkCreateRequest) -> dict:
    """Create a Docker network."""
    name = body.name.strip()
    if not _VALID_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid network name")
    driver = (body.driver or "bridge").strip() or "bridge"
    client = _get_docker()
    try:
        existing = await asyncio.to_thread(client.networks.list, names=[name])
        if existing:
            raise HTTPException(status_code=409, detail=f"Network '{name}' already exists")
        network = await asyncio.to_thread(client.networks.create, name, driver=driver)
        emit_event("info", "Network created", name, source="docker")
        return {"ok": True, "network": docker_ops.network_dict(network)}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to create network %s: %s", name, exc, exc_info=True)
        raise HTTPException(status_code=503, detail=f"Failed to create network: {exc}") from exc


@router.delete("/networks/{name}", dependencies=[Depends(require_admin)])
async def delete_network(name: str) -> dict:
    """Remove a Docker network if unused and not built-in."""
    if not _VALID_NAME.match(name):
        raise HTTPException(status_code=400, detail="Invalid network name")
    if name in ("bridge", "host", "none"):
        raise HTTPException(status_code=409, detail=f"Network '{name}' is built-in and cannot be removed")
    client = _get_docker()
    try:
        network = await asyncio.to_thread(client.networks.get, name)
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail=f"Network '{name}' not found") from None
    except Exception as exc:
        logger.error("Failed to get network %s: %s", name, exc, exc_info=True)
        raise HTTPException(status_code=503, detail=f"Failed to get network: {exc}") from exc

    containers = network.attrs.get("Containers") or {}
    if containers:
        raise HTTPException(status_code=409, detail=f"Network '{name}' is in use by containers")

    try:
        await asyncio.to_thread(network.remove)
        emit_event("warning", "Network removed", name, source="docker")
        return {"ok": True, "name": name}
    except docker.errors.APIError as exc:
        logger.error("Failed to remove network %s: %s", name, exc, exc_info=True)
        if getattr(exc, "response", None) and exc.response.status_code == 409:
            raise HTTPException(status_code=409, detail=f"Network '{name}' is in use") from exc
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Failed to remove network %s: %s", name, exc, exc_info=True)
        raise HTTPException(status_code=503, detail=f"Failed to remove network: {exc}") from exc


@router.get("/docker/stats", dependencies=[Depends(require_admin)])
async def docker_stats(names: Optional[str] = Query(None)) -> dict:
    """Return per-container resource stats (CPU, RAM, network).

    Admin-only. Optional ``?names=a,b`` filters to specific containers.
    Stopped containers return zeros/None. Missing containers are skipped.
    """
    try:
        client = _get_docker()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Docker daemon unreachable: %s", exc)
        raise HTTPException(status_code=503, detail=f"Docker daemon unreachable: {exc}") from exc

    # Resolve containers to sample
    if names:
        name_list = [n.strip() for n in names.split(",") if n.strip()]
        containers = []
        for n in name_list:
            try:
                c = await asyncio.to_thread(client.containers.get, n)
                containers.append(c)
            except docker.errors.NotFound:
                logger.warning("Container %s not found, skipping", n)
                continue
            except Exception as exc:
                logger.error("Failed to get container %s: %s", n, exc)
                continue
    else:
        try:
            containers = await asyncio.to_thread(client.containers.list, all=True)
        except Exception as exc:
            logger.error("Failed to list containers: %s", exc)
            raise HTTPException(status_code=503, detail=f"Failed to list containers: {exc}") from exc

    stats_list = []
    for c in containers:
        if c.status != "running":
            stats_list.append(
                {
                    "name": c.name,
                    "id": c.short_id,
                    "cpu_percent": 0.0,
                    "mem_usage": None,
                    "mem_limit": None,
                    "mem_percent": None,
                    "net_rx_bytes": 0,
                    "net_tx_bytes": 0,
                }
            )
            continue
        try:
            # docker-py returns a generator for stream=True; we pull the first snapshot
            gen = await asyncio.to_thread(c.stats, stream=True)
            s = next(gen)  # type: ignore[arg-type]
        except StopIteration:
            logger.warning("Container %s returned no stats", c.name)
            continue
        except docker.errors.NotFound:
            logger.warning("Container %s disappeared during stats collection", c.name)
            continue
        except Exception as exc:
            logger.error("Failed to collect stats for %s: %s", c.name, exc)
            continue

        cpu_percent = docker_ops.compute_cpu_percent(s)  # type: ignore[arg-type]
        mem_stats = s.get("memory_stats", {}) or {}
        mem_usage = mem_stats.get("usage")
        mem_limit = mem_stats.get("limit")
        mem_percent = None
        if mem_usage and mem_limit:
            try:
                mem_percent = round(float(mem_usage) / float(mem_limit) * 100, 2)
            except Exception:
                mem_percent = None

        networks = s.get("networks", {}) or {}
        net_rx = sum(int(v.get("rx_bytes", 0) or 0) for v in networks.values())
        net_tx = sum(int(v.get("tx_bytes", 0) or 0) for v in networks.values())

        stats_list.append(
            {
                "name": c.name,
                "id": c.short_id,
                "cpu_percent": cpu_percent,
                "mem_usage": mem_usage,
                "mem_limit": mem_limit,
                "mem_percent": mem_percent,
                "net_rx_bytes": net_rx,
                "net_tx_bytes": net_tx,
            }
        )

    return {"stats": stats_list}
