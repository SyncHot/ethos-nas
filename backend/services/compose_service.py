"""Compose project management (P2-08 split of routers/docker.py).

docker-compose stamps every container with project labels (working dir, config
files). We mirror those into a small registry store so that `up` keeps working
after `down` has removed all of a project's containers.

All persistence goes through services/json_store.py (P0-10 pattern); this module
owns the compose registry file and every compose command decision. The router
keeps only HTTP concerns: validation, client acquisition and error mapping.
"""

import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from backend.config import settings
from backend.services import docker_ops, json_store, package_env, packages_store
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.compose_service")

COMPOSE_REGISTRY_FILE = settings.DATA_DIR / "compose_projects.json"

# One Store per path per process — the registry has a single writer set here.
_STORE = json_store.get(COMPOSE_REGISTRY_FILE, dict)

VALID_PROJECT = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-]{0,62}$")
ACTIONS = {"up", "down", "destroy"}

_DEFAULT_COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
COMPOSE_TIMEOUT_SECONDS = 600


def load_registry() -> dict:
    """``{project: {working_dir, config_files, updated_at}}`` — default when missing/corrupt."""
    return _STORE.load()


def save_registry(registry: dict) -> None:
    _STORE.save(registry)


def installed_package_ids() -> set[str]:
    """Packages ids — their compose projects are the system stacks.

    The installer runs ``docker compose -p <pkg_id>``, so a project whose name
    matches an installed package was created and is updated by Packages.
    """
    try:
        return {str(p.get("id") or "") for p in packages_store.load_installed() if p.get("id")}
    except Exception:
        logger.error("Failed to read installed packages for compose grouping", exc_info=True)
        return set()


def locations_from_containers(containers) -> dict:
    """Map project name -> {working_dir, config_files} from container labels."""
    locations: dict[str, dict] = {}
    for c in containers:
        labels = ((c.attrs.get("Config") or {}).get("Labels")) or {}
        project = labels.get("com.docker.compose.project", "")
        if not project:
            continue
        entry = locations.setdefault(project, {"working_dir": "", "config_files": []})
        wd = labels.get("com.docker.compose.project.working_dir", "")
        if wd and not entry["working_dir"]:
            entry["working_dir"] = wd
        for f in filter(
            None, (p.strip() for p in labels.get("com.docker.compose.project.config_files", "").split(","))
        ):
            if f not in entry["config_files"]:
                entry["config_files"].append(f)
    return locations


def remember_locations(live: dict) -> None:
    """Persist live project locations (only when something new appeared/changed)."""
    registry = load_registry()
    changed = False
    for name, loc in live.items():
        if not loc["working_dir"] and not loc["config_files"]:
            continue
        prev = registry.get(name)
        if not prev or prev.get("working_dir") != loc["working_dir"] or prev.get("config_files") != loc["config_files"]:
            registry[name] = {
                "working_dir": loc["working_dir"],
                "config_files": loc["config_files"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            changed = True
    if changed:
        save_registry(registry)


def record_location(name: str, working_dir: str, config_files: list[str]) -> None:
    """Remember a project's location so `up` works after this action removes all containers."""
    registry = load_registry()
    registry[name] = {
        "working_dir": working_dir,
        "config_files": config_files,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_registry(registry)


def resolve_project_location(name: str, containers) -> tuple[str, list[str]]:
    """Resolve (working_dir, config_files) for a project.

    Live container labels win; the remembered registry is the fallback so that
    `up` works after `down` removed every container of the project.
    """
    live = locations_from_containers(containers).get(name, {})
    working_dir = live.get("working_dir", "")
    config_files = list(live.get("config_files", []))
    if not working_dir and not config_files:
        reg = load_registry().get(name, {})
        working_dir = reg.get("working_dir", "")
        config_files = list(reg.get("config_files", []))
    # Compose auto-discovers docker-compose.{yml,yaml} in the cwd, so a missing
    # working dir can be derived from the config file location.
    if not working_dir and config_files:
        working_dir = str(Path(config_files[0]).parent)
    return working_dir, config_files


def location_problem(working_dir: str, config_files: list[str]) -> str:
    """Explain why `docker compose` cannot run for a project, or '' when it can.

    A project's containers remember the *directory* they were created from, but
    that directory can outlive the compose file (e.g. a project started from a
    temp dir that was cleaned up). Checking the directory alone made the UI
    offer Down/Destroy buttons that could only ever fail.
    """
    if not working_dir:
        return "no compose location is known for this project"
    if not Path(working_dir).is_dir():
        return f"the compose directory {working_dir} no longer exists"
    if config_files:
        missing = [f for f in config_files if not Path(f).is_file()]
        if missing:
            return f"compose file missing: {', '.join(missing)}"
        return ""
    if not any((Path(working_dir) / name).is_file() for name in _DEFAULT_COMPOSE_FILES):
        return f"no compose file found in {working_dir}"
    return ""


def teardown_by_label(client, name: str, remove_volumes: bool) -> str:
    """Tear a compose project down using its labels instead of its compose file.

    Container/network/volume labels carry the project name, so this reproduces
    `docker compose down [--volumes]` even when the compose file is gone and the
    stack would otherwise be impossible to remove from the UI.
    """
    selector: dict[str, str | list[str] | bool] = {"label": f"com.docker.compose.project={name}"}
    removed: list[str] = []
    skipped: list[str] = []

    for container in client.containers.list(all=True, filters=selector):
        try:
            container.remove(force=True, v=remove_volumes)
            removed.append(docker_ops.container_label(container))
        except Exception as exc:
            skipped.append(f"{docker_ops.container_label(container)} ({exc})")

    for network in client.networks.list(filters=selector):
        try:
            network.remove()
            removed.append(f"network {network.name}")
        except Exception as exc:
            skipped.append(f"network {network.name} ({exc})")

    if remove_volumes:
        for volume in client.volumes.list(filters=selector):
            try:
                volume.remove(force=True)
                removed.append(f"volume {volume.name}")
            except Exception as exc:
                skipped.append(f"volume {volume.name} ({exc})")

    if not removed and not skipped:
        return "nothing to remove"
    summary = f"removed {', '.join(removed)}" if removed else "nothing removed"
    if skipped:
        summary += f"; could not remove {', '.join(skipped[:3])}"
    return summary


def build_command(action: str, name: str, config_files: list[str]) -> list[str]:
    """Assemble the `docker compose` argv for a project action (argument list only)."""
    cmd = ["docker", "compose"]
    for f in config_files:
        cmd += ["-f", f]
    cmd += ["-p", name]
    if action == "up":
        # --remove-orphans: an `up` that follows a renamed/removed service used to
        # leave the stale container behind, so the project never looked fully up.
        cmd += ["up", "-d", "--remove-orphans"]
    elif action == "down":
        cmd += ["down"]
    else:  # destroy
        cmd += ["down", "--volumes", "--remove-orphans"]
    return cmd


def run_compose(action: str, name: str, working_dir: str, config_files: list[str]) -> subprocess.CompletedProcess:
    """Run `docker compose` for a project synchronously.

    Timeouts are logged and surfaced as 504 — never swallowed into a 200 dict.
    """
    cmd = build_command(action, name, config_files)
    # Package stacks interpolate `${ETHOS_PACKAGE_DATA_DIR}` and their stored
    # settings, so the same environment the installer uses has to reach compose
    # here too — otherwise `docker compose down` dies on
    # `invalid spec: :/var/lib/grafana: empty section between colons`.
    env = package_env.compose_env(name)
    try:
        return subprocess.run(
            cmd,
            cwd=working_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=COMPOSE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        logger.error("compose %s for project %s timed out after %ss", action, name, COMPOSE_TIMEOUT_SECONDS)
        raise HTTPException(
            status_code=504,
            detail=f"Compose command timed out after {COMPOSE_TIMEOUT_SECONDS // 60} minutes",
        ) from None


def list_projects(containers) -> dict:
    """Assemble the compose project listing: live ones plus remembered (stopped) locations."""
    live = locations_from_containers(containers)
    remember_locations(live)  # keep registry fresh for later `up`
    registry = load_registry()

    by_project: dict[str, list] = {}
    for c in containers:
        labels = ((c.attrs.get("Config") or {}).get("Labels")) or {}
        project = labels.get("com.docker.compose.project", "")
        if project:
            by_project.setdefault(project, []).append(c)

    projects = []
    installed = installed_package_ids()
    for name in sorted(set(live) | set(registry)):
        loc_live = live.get(name, {})
        loc_reg = registry.get(name, {})
        working_dir = loc_live.get("working_dir") or loc_reg.get("working_dir", "")
        config_files = loc_live.get("config_files") or loc_reg.get("config_files", [])
        members = by_project.get(name, [])
        problem = location_problem(working_dir, config_files)
        projects.append(
            {
                "name": name,
                "working_dir": working_dir,
                "config_files": config_files,
                "container_count": len(members),
                "running_count": sum(1 for c in members if c.status == "running"),
                "restarting_count": sum(1 for c in members if c.status == "restarting"),
                # Packages owns the stack (project name == package id); the UI
                # groups these as system apps and shows them with the `ethos-` prefix.
                "managed": name in installed,
                "package_id": name if name in installed else "",
                # Whether we can run compose commands for this project — and, when we
                # cannot, a human-readable reason the UI can show instead of failing.
                "known_location": not problem,
                "location_problem": problem,
            }
        )
    return {"projects": projects}


def run_project_action(client, name: str, action: str, containers) -> dict:
    """Run `docker compose` for a project: up (-d), down, or destroy (down --volumes).

    Synchronous — the router offloads it with ``asyncio.to_thread``. Raises
    HTTPException for every failure mode (409 location problem, 504 timeout,
    500 compose failure); only success returns a dict.
    """
    working_dir, config_files = resolve_project_location(name, containers)
    problem = location_problem(working_dir, config_files)
    if problem:
        # The compose file can disappear while its containers stay behind (a
        # project started from a temp dir is the usual case). Removing by label
        # keeps `down`/`destroy` working instead of stranding the stack forever.
        if action in {"down", "destroy"}:
            summary = teardown_by_label(client, name, action == "destroy")
            return {
                "ok": True,
                "project": name,
                "action": action,
                "output": f"{summary} (compose file unavailable: {problem})",
            }
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot {action} '{name}': {problem}. "
                "Point the project at its compose file again, or use Down/Destroy to remove it."
            ),
        )

    try:
        proc = run_compose(action, name, working_dir, config_files)
    except HTTPException:
        raise  # timeout already logged and mapped to 504
    except Exception as exc:
        logger.error("Failed to run compose %s for project %s: %s", action, name, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to run compose: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-800:]
        logger.error("compose %s for project %s failed: %s", action, name, err)
        if action in {"down", "destroy"}:
            # Removal only needs the labels: never leave a stack running because
            # compose refused to render its file (missing variable, bad YAML…).
            summary = teardown_by_label(client, name, action == "destroy")
            emit_event("warning", f"Compose project {action} by labels", name, source="docker")
            return {
                "ok": True,
                "project": name,
                "action": action,
                "output": f"{summary} (compose failed: {err[-200:]})",
            }
        conflict = docker_ops.explain_port_conflict(client, err)
        if conflict:
            raise HTTPException(status_code=409, detail=conflict)
        raise HTTPException(status_code=500, detail=f"compose {action} failed: {err}")

    record_location(name, working_dir, config_files)
    emit_event("info", f"Compose project {action}", name, source="docker")
    # Docker Compose v2 writes progress/status (e.g. "Container … Recreated") to stderr,
    # not stdout. Combine both streams and keep a sensible limit after combination.
    combined = "\n".join(filter(None, [proc.stdout or "", proc.stderr or ""]))
    combined = combined.strip()
    # Keep up to 4000 chars total, preserving the start (where Recreated often appears)
    # and the end. If longer, keep head + tail with ellipsis.
    if len(combined) > 4000:
        head = combined[:2000]
        tail = combined[-2000:]
        output = f"{head}\n... (truncated {len(combined) - 4000} chars) ...\n{tail}"
    else:
        output = combined
    return {"ok": True, "project": name, "action": action, "output": output}
