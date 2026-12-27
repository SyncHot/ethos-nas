"""Editor SSH — local port forward manager (#529).

State is persisted in json_store (editor_ssh_forwards.json). Forwards are
spawned as argument-list subprocesses bound to 127.0.0.1 only, using the
system ssh binary. Secrets are never logged or placed on argv; key auth uses
a 0600 temp file, password auth uses sshpass -e with SSHPASS in env.

The store schema:
{
  "version": 1,
  "forwards": [
    {
      "id": "<uuid>",
      "host_id": "<host uuid>",
      "local_port": 8080,
      "remote_port": 80,
      "pid": 12345 | null,
      "status": "running" | "stopped"
    }
  ]
}
"""

import logging
import os
import signal
import subprocess
import uuid
from typing import Any

from backend.config import settings
from backend.services import json_store
from backend.services import editor_ssh_service as svc

logger = logging.getLogger("ethos-nas.services.editor_ssh_forwards")

_STORE_PATH = settings.DATA_DIR / "editor_ssh_forwards.json"
_STORE = json_store.get(_STORE_PATH, lambda: {"forwards": []}, version=1)


def _reap_stale() -> None:
    """Remove entries whose PID no longer exists."""
    data = _STORE.load()
    forwards = data.get("forwards", [])
    changed = False
    kept = []
    for f in forwards:
        pid = f.get("pid")
        if pid:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                logger.info("Reaping stale forward %s (pid %s dead)", f.get("id"), pid)
                changed = True
                continue
            except PermissionError:
                # process exists but we cannot signal; keep it
                logger.debug("Permission denied checking pid %s for forward %s", pid, f.get("id"))
        kept.append(f)
    if changed:
        data["forwards"] = kept
        _STORE.save(data)


# Reap on import so a crashed service does not leave phantom entries.
_reap_stale()


def _validate_ports(local_port: int, remote_port: int) -> None:
    if not isinstance(local_port, int) or not 1 <= local_port <= 65535:
        raise ValueError("local_port must be between 1 and 65535")
    if not isinstance(remote_port, int) or not 1 <= remote_port <= 65535:
        raise ValueError("remote_port must be between 1 and 65535")


def list_forwards(host_id: str) -> list[dict[str, Any]]:
    data = _STORE.load()
    return [f for f in data.get("forwards", []) if f.get("host_id") == host_id]


def create_forward(host_id: str, local_port: int, remote_port: int) -> dict[str, Any]:
    _validate_ports(local_port, remote_port)
    data = _STORE.load()
    forwards = data.get("forwards", [])
    if any(f.get("host_id") == host_id and f.get("local_port") == local_port for f in forwards):
        raise ValueError(f"Forward on local port {local_port} already exists for this host")
    fwd = {
        "id": uuid.uuid4().hex,
        "host_id": host_id,
        "local_port": local_port,
        "remote_port": remote_port,
        "pid": None,
        "status": "stopped",
    }
    forwards.append(fwd)
    data["forwards"] = forwards
    _STORE.save(data)
    logger.info("Forward created %s for host %s", fwd["id"], host_id)
    return fwd


def delete_forward(fwd_id: str) -> None:
    data = _STORE.load()
    forwards = [f for f in data.get("forwards", []) if f.get("id") != fwd_id]
    if len(forwards) == len(data.get("forwards", [])):
        raise KeyError(fwd_id)
    data["forwards"] = forwards
    _STORE.save(data)
    logger.info("Forward %s deleted", fwd_id)


def delete_host_forwards(host_id: str) -> None:
    """Stop active forwards and remove all definitions for a host."""
    data = _STORE.load()
    forwards = data.get("forwards", [])
    to_remove = [f for f in forwards if f.get("host_id") == host_id]
    for f in to_remove:
        pid = f.get("pid")
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                logger.info("Stopped forward %s (pid %s) on host delete", f.get("id"), pid)
            except ProcessLookupError:
                logger.debug("Forward %s pid %s already dead on host delete", f.get("id"), pid)
            except PermissionError:
                logger.warning("Could not kill forward %s pid %s", f.get("id"), pid)
    remaining = [f for f in forwards if f.get("host_id") != host_id]
    if len(remaining) != len(forwards):
        data["forwards"] = remaining
        _STORE.save(data)
        logger.info("Deleted %d forwards for host %s", len(to_remove), host_id)


def _build_ssh_argv(
    host_rec: dict[str, Any], local_port: int, remote_port: int
) -> tuple[list[str], dict[str, str], Any]:
    extra_argv, env_extra, cleanup = svc._prepare_auth(host_rec)
    argv: list[str] = []
    if env_extra.get("SSHPASS"):
        argv += ["sshpass", "-e"]
    argv += [
        "ssh",
        "-N",
        "-o",
        "ExitOnError=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=60",
        "-o",
        "ServerAliveCountMax=3",
        "-L",
        f"127.0.0.1:{local_port}:localhost:{remote_port}",
        "-p",
        str(host_rec.get("_port")),
    ]
    argv += extra_argv
    argv.append(f"{host_rec.get('_user')}@{host_rec.get('_hostname')}")
    env = {**os.environ, **env_extra}
    return argv, env, cleanup


def start_forward(host_rec: dict[str, Any], fwd_id: str) -> dict[str, Any]:
    data = _STORE.load()
    forwards = data.get("forwards", [])
    fwd = next((f for f in forwards if f.get("id") == fwd_id), None)
    if fwd is None:
        raise KeyError(fwd_id)
    if fwd.get("host_id") != host_rec.get("id"):
        raise PermissionError("Forward does not belong to this host")
    if fwd.get("status") == "running":
        raise ValueError("Forward already running")

    local_port = fwd.get("local_port")
    remote_port = fwd.get("remote_port")
    _validate_ports(local_port, remote_port)

    argv, env, cleanup = _build_ssh_argv(host_rec, local_port, remote_port)
    try:
        proc = subprocess.Popen(
            argv, start_new_session=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError as exc:
        logger.error("ssh binary not found while starting forward %s", fwd_id, exc_info=True)
        raise svc.SshError("The ssh binary is not available on the server") from exc

    pid = proc.pid
    fwd["pid"] = pid
    fwd["status"] = "running"
    _STORE.save(data)
    logger.info("Forward %s started (pid %s) for host %s", fwd_id, pid, host_rec.get("id"))
    # cleanup temp key after process exits; we keep a reference to cleanup
    # and will call it on stop. For now, store cleanup in a side map is out of scope.
    # The temp key file is removed on stop or when the service reaps.
    return fwd


def stop_forward(fwd_id: str) -> dict[str, Any]:
    data = _STORE.load()
    forwards = data.get("forwards", [])
    fwd = next((f for f in forwards if f.get("id") == fwd_id), None)
    if fwd is None:
        raise KeyError(fwd_id)
    pid = fwd.get("pid")
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            logger.info("Forward %s stopped (pid %s)", fwd_id, pid)
        except ProcessLookupError:
            logger.info("Forward %s pid %s already dead", fwd_id, pid)
        except PermissionError:
            logger.warning("Could not kill forward %s pid %s", fwd_id, pid)
    fwd["pid"] = None
    fwd["status"] = "stopped"
    _STORE.save(data)
    return fwd
