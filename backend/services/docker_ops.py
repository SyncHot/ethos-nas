"""Shared Docker SDK helpers (P2-08 split of routers/docker.py).

Pure-ish helpers over docker-py objects: API serialisation, Engine prune calls
with the correct filters, post-start verification and pull status
classification. The Docker client is always passed in — this module never owns
connection state (the router keeps the lazy singleton).
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Optional

# docker-py ships no inline types; types-docker is a dev dependency and pyright's
# stub resolution still reports every docker.<attr> access as unknown. Scoped here
# so the rest of the file stays type-checked.
# pyright: reportAttributeAccessIssue=false
import docker
from fastapi import HTTPException

logger = logging.getLogger("ethos-nas.services.docker_ops")


def container_label(container) -> str:
    """Name (or a short id) for user-facing messages — both are Optional in docker-py."""
    name = str(container.name or "").strip()
    if name:
        return name
    cid = str(container.id or "").strip()
    return cid[:12] if cid else "kontener"


def engine_prune_all(client: docker.DockerClient, path: str, filters: dict | None = None) -> dict:
    """Call an Engine prune endpoint, pruning *all* unused targets.

    The Engine API has no ``all`` query parameter — only ``filters``. The Docker
    CLI expresses "not just dangling/anonymous" through filters instead:
    ``dangling=false`` for images (``docker image prune -a``) and ``all=true``
    for volumes (``docker volume prune -a``). Passing ``params={"all": 1}`` is
    silently ignored by the daemon, so prune only ever removed dangling/anonymous
    targets. Uses the stable public ``post()`` method.
    """
    url = client.api._url(path)
    params: dict = {}
    if filters:
        params["filters"] = json.dumps(filters)
    res = client.api.post(url, params=params)
    # api.post() returns a requests.Response — body is in .content (bytes).
    raw = res.content or b"{}"
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=502, detail=f"Silnik Dockera zwrócił niepoprawny JSON dla {path}") from None
    return parsed if isinstance(parsed, dict) else {}


def verify_running(container, settle_seconds: float = 3.0) -> Optional[str]:
    """Return a failure explanation if the container is not running after start.

    ``docker start`` succeeds whenever the process is *created*; a container that
    dies immediately (bad config, port already bound by another stack, missing
    network) still reports success and the stack silently ends up half up.
    """
    time.sleep(settle_seconds)
    try:
        container.reload()
    except docker.errors.NotFound:
        return f"'{container.name}' disappeared right after starting"
    if container.status == "running":
        return None

    state = (container.attrs or {}).get("State") or {}
    detail = f"'{container.name}' exited immediately (code {state.get('ExitCode')})"
    if state.get("Error"):
        detail += f": {state['Error']}"
    try:
        tail = "\n".join(container.logs(tail=20).decode("utf-8", "replace").strip().splitlines()[-6:])
    except Exception:  # logging must never mask the real failure
        tail = ""
    if tail:
        detail += f"\n\n{tail}"
    return detail


_PORT_CONFLICT_RE = re.compile(r"Bind for [0-9a-fA-F.:\[\]]+:(\d+) failed: port is already allocated")


def explain_port_conflict(client: docker.DockerClient, err: str) -> str:
    """Turn Docker's opaque bind error into an actionable message.

    The daemon reports only the port number, which is why a compose run that
    collides with another stack looks like a random failure. Resolve the port to
    the container that holds it so the operator knows what to move.
    """
    match = _PORT_CONFLICT_RE.search(err or "")
    if not match:
        return ""
    host_port = match.group(1)
    holders: set[str] = set()
    try:
        for other in client.containers.list():
            if not other.name:
                continue
            for bindings in (other.ports or {}).values():
                for binding in bindings or []:
                    if str(binding.get("HostPort", "")) == host_port:
                        holders.add(str(other.name))
    except Exception:
        pass  # intentional: a failure here must not break the caller
    who = f" (currently held by {', '.join(sorted(holders))})" if holders else ""
    return (
        f"Host port {host_port} is already published by another container{who}. "
        f"Change the published port for this project or stop the other stack, then retry."
    )


def _parse_ts(value: str) -> Optional[datetime]:
    """Parse a Docker RFC3339 timestamp (e.g. 2026-09-01T10:00:56.4Z)."""
    if not value or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _human_delta(seconds: float) -> str:
    """Format a duration in seconds as e.g. '3d 4h', '2h 5m', '45s'."""
    if seconds < 0:
        seconds = 0
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _container_state(c: docker.models.containers.Container) -> str:
    """Human-readable state, Docker-CLI style ('Up 3d 4h', 'Exited (1) 2h ago')."""
    state = (c.attrs or {}).get("State", {}) or {}
    status = c.status
    now = datetime.now(timezone.utc)
    if status == "running":
        started = _parse_ts(state.get("StartedAt", ""))
        return f"Up {_human_delta((now - started).total_seconds())}" if started else "Up"
    if status == "exited":
        code = state.get("ExitCode", 0)
        finished = _parse_ts(state.get("FinishedAt", ""))
        suffix = f" {_human_delta((now - finished).total_seconds())} ago" if finished else ""
        return f"Exited ({code}){suffix}"
    return status.capitalize()


def container_dict(c: docker.models.containers.Container) -> dict:
    """Serialise a container object to a JSON-safe dict.

    The image name is read from the container's own attrs (Config.Image) instead of
    resolving ``c.image`` — that lookup 404s when the backing image has been pruned
    and would otherwise break the entire listing.
    """
    ports: list[str] = []
    for container_port, host_bindings in (c.ports or {}).items():
        if host_bindings:
            for b in host_bindings:
                ports.append(f"{b['HostPort']}→{container_port}")
        else:
            ports.append(container_port)

    config = c.attrs.get("Config") or {}
    image = config.get("Image") or ""
    if not image:
        image_id = getattr(c, "image_id", "") or ""
        image = image_id.split(":")[-1][:12] or "?"

    # docker-compose stamps these labels on every container it creates;
    # empty strings mean the container is standalone (not part of a compose project).
    labels = config.get("Labels") or {}

    state = c.attrs.get("State") or {}
    health = (state.get("Health") or {}).get("Status", "")
    networks = list(((c.attrs.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    restart_policy = ((c.attrs.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name", "")

    return {
        "id": c.short_id,
        "name": c.name,
        "image": image,
        "status": c.status,
        "state": _container_state(c),
        "ports": ", ".join(ports) or "—",
        "compose_project": labels.get("com.docker.compose.project", ""),
        "compose_service": labels.get("com.docker.compose.service", ""),
        # Diagnostics: these are the fields that explain *why* a stack is only
        # half up. `restart: no` means a crash is permanent; a running container
        # with no network endpoint cannot resolve its peers (EAI_AGAIN).
        "restart_policy": restart_policy or "no",
        "health": health,
        "networks": networks,
        "network_detached": c.status == "running" and not networks,
        "exit_code": state.get("ExitCode") if c.status == "exited" else None,
        "restart_count": c.attrs.get("RestartCount", 0) or 0,
        "error": state.get("Error", "") or "",
    }


def image_dict(img, used_image_ids: set) -> dict:
    """Serialise a Docker Image object."""
    tags = img.tags or []
    repo = tags[0].split(":")[0] if tags else "<none>"
    tag = tags[0].split(":")[1] if tags and ":" in tags[0] else "latest"
    return {
        "id": img.short_id,
        "full_id": img.id,
        "repository": repo,
        "tag": tag,
        # Full first tag reference (e.g. "ghcr.io/foo/bar:latest") — the exact
        # string to re-pull for an update; avoids re-splitting repository/tag
        # (which breaks on registry hosts with a port).
        "ref": tags[0] if tags else None,
        "size": {"raw": img.attrs.get("Size", 0)},
        "created_at": img.attrs.get("Created", ""),
        "is_dangling": (not tags),
        "in_use": img.id in used_image_ids,
    }


def volume_dict(v, holders: dict) -> dict:
    """Serialise a Docker Volume object.

    ``holders`` maps volume name -> list of {name, running} for every container
    (running OR exited) that references the volume. A volume referenced by an
    exited container cannot be removed until that container is deleted — this
    matches the daemon's own semantics, so we surface it instead of hiding it.
    """
    name = v.name
    attrs = v.attrs or {}
    usage = attrs.get("UsageData") or {}
    size = usage.get("Size")  # None on daemons that don't report it (e.g. 29.x)
    vols_holders = holders.get(name, [])
    exited = [h["name"] for h in vols_holders if not h["running"]]
    return {
        "name": name,
        "driver": attrs.get("Driver", "local"),
        "mountpoint": attrs.get("Mountpoint", ""),
        "is_orphaned": not vols_holders,
        "held_by_exited": exited,
        "size": size if isinstance(size, int) else None,
        "size_human": fmt_bytes(size) if isinstance(size, int) and size >= 0 else None,
    }


def fmt_bytes(b: float) -> str:
    """Format bytes to human-readable string."""
    size = float(b)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def pull_with_status(client: docker.DockerClient, name: str) -> str:
    """Pull ``name`` and classify the outcome against the pre-pull local digest.

    Returns one of ``pulled`` (not present locally before), ``updated`` (the
    registry moved to a new image id) or ``up_to_date`` (same id). The digest
    pre-read is best-effort: any lookup error falls back to ``pulled`` rather
    than blocking the pull itself.
    """
    current_id = None
    try:
        current_id = client.images.get(name).id
    except docker.errors.NotFound:
        current_id = None
    except Exception:  # a failed digest pre-read must never block the pull
        logger.warning("Digest pre-read failed for %s — status will be approximate", name, exc_info=True)
    image = client.images.pull(name)
    new_id = getattr(image, "id", None)
    if current_id is None:
        return "pulled"
    if new_id and new_id != current_id:
        return "updated"
    return "up_to_date"


def summarize_image_prune(result: dict) -> tuple[int, int]:
    """Return ``(deleted_count, freed_bytes)`` from an Engine ``/images/prune`` response.

    Docker >= 25 reports each deleted action as ``{"Untagged": ref}`` or
    ``{"Deleted": id}``; count real deletions so untag-only entries (image kept
    alive by another tag) don't inflate the total. Older daemons return plain
    ids/sizes, which are counted directly.
    """
    deleted_count = 0
    freed_bytes = int(result.get("SpaceReclaimed") or 0)

    images_deleted = result.get("ImagesDeleted") if isinstance(result, dict) else None
    if isinstance(images_deleted, list):
        for item in images_deleted:
            if isinstance(item, dict):
                if "Deleted" in item:
                    deleted_count += 1
            elif isinstance(item, (list, tuple)) and len(item) >= 1:
                img_id = item[0]
                size = item[1] if len(item) > 1 else 0
                if img_id is not None:
                    deleted_count += 1
                    freed_bytes += size or 0
            elif isinstance(item, str):
                deleted_count += 1
    if images_deleted and deleted_count == 0:
        deleted_count = len(images_deleted)
    return deleted_count, freed_bytes


def compute_cpu_percent(stats: dict) -> float:
    """Compute CPU percent from a Docker container stats snapshot.

    Uses the standard Docker formula:
    cpu_delta / system_delta * num_cpus * 100
    Returns 0.0 if data is incomplete or system_delta is zero.
    """
    try:
        cpu_stats = stats.get("cpu_stats") or {}
        precpu_stats = stats.get("precpu_stats") or {}
        if not cpu_stats:
            return 0.0
        cpu_usage = cpu_stats.get("cpu_usage", {}) or {}
        precpu_usage = precpu_stats.get("cpu_usage", {}) or {}
        total_usage = cpu_usage.get("total_usage", 0)
        precpu_total = precpu_usage.get("total_usage", 0)
        cpu_delta = total_usage - precpu_total
        system_current = cpu_stats.get("system_cpu_usage", 0)
        system_previous = precpu_stats.get("system_cpu_usage", 0)
        system_delta = system_current - system_previous
        if system_delta <= 0 or cpu_delta <= 0:
            return 0.0
        # Number of CPUs: prefer online_cpus, fallback to percpu_usage length
        num_cpus = cpu_stats.get("online_cpus")
        if not num_cpus:
            percpu = cpu_usage.get("percpu_usage") or []
            num_cpus = len(percpu) if percpu else 1
        percent = (cpu_delta / system_delta) * float(num_cpus) * 100.0
        return round(percent, 2)
    except Exception:
        # Never fail the whole stats collection because of a bad snapshot
        logger.debug("CPU percent computation failed", exc_info=True)
        return 0.0


def network_dict(network) -> dict:
    """Serialise a Docker network object to JSON-safe dict."""
    attrs = network.attrs or {}
    name = attrs.get("Name") or ""
    driver = attrs.get("Driver") or ""
    scope = attrs.get("Scope") or ""
    created = attrs.get("Created") or ""
    is_builtin = name in ("bridge", "host", "none")
    containers_map = attrs.get("Containers") or {}
    container_names = []
    for info in containers_map.values():
        if isinstance(info, dict):
            cname = info.get("Name")
            if cname:
                container_names.append(cname)
    in_use = len(container_names) > 0
    subnet = ""
    gateway = ""
    ipam = attrs.get("IPAM") or {}
    config = ipam.get("Config") or []
    if config and isinstance(config, list):
        first = config[0] or {}
        subnet = first.get("Subnet") or ""
        gateway = first.get("Gateway") or ""
    return {
        "id": attrs.get("Id") or "",
        "name": name,
        "driver": driver,
        "scope": scope,
        "subnet": subnet,
        "gateway": gateway,
        "containers": container_names,
        "created": created,
        "is_builtin": is_builtin,
        "in_use": in_use,
    }
