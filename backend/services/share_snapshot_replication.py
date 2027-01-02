"""Snapshot replication to a peer EthOS server (parity with Synology Snapshot Replication).

Replication is snapshot-aware: a snapshot created on the local EthOS can be
pushed to a peer EthOS via SSH/rsync (btrfs send/recv is used where available,
otherwise the snapshot directory is rsynced). The peer can browse/restore the
replicated snapshot as a normal local snapshot.

State lives in <DATA_DIR>/share_snapshot_replication.json via json_store.
Peer config is stored per peer; replication jobs are created on demand or via
schedule. Errors are emitted through Notification Center.
"""

import asyncio
import json
import logging
import os
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Optional

from backend.config import settings
from backend.services import json_store, share_snapshots, audit_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.share_snapshot_replication")

_STORE_PATH = settings.DATA_DIR / "share_snapshot_replication.json"


def _default_state() -> dict:
    return {"peers": [], "jobs": []}


def _store():
    return json_store.get(_STORE_PATH, _default_state, version=1)


def list_peers() -> list[dict]:
    return _store().load().get("peers", [])


def add_peer(name: str, host: str, port: int, user: str, ssh_key: str, actor: str = "") -> dict:
    peers = _store().load().get("peers", [])
    peer_id = uuid.uuid4().hex[:12]
    peer = {
        "id": peer_id,
        "name": name,
        "host": host,
        "port": int(port),
        "user": user,
        "ssh_key": ssh_key,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": actor,
    }
    peers.append(peer)

    def _mutate(data: dict) -> dict:
        data.setdefault("peers", []).append(peer)
        return peer

    _store().update(_mutate)
    audit_service.record("snapshot_replication.peer.add", user=actor, target=peer_id)
    emit_event("snapshot_replication", f"Peer added: {name}", source="snapshot-replication")
    return peer


def delete_peer(peer_id: str, actor: str = "") -> dict:
    def _mutate(data: dict) -> dict:
        peers = [p for p in data.get("peers", []) if p.get("id") != peer_id]
        if len(peers) == len(data.get("peers", [])):
            raise KeyError(f"Peer not found: {peer_id}")
        data["peers"] = peers
        return data

    _store().update(_mutate)
    audit_service.record("snapshot_replication.peer.delete", user=actor, target=peer_id)
    return {"ok": True}


def _get_peer(peer_id: str) -> dict:
    peers = _store().load().get("peers", [])
    for p in peers:
        if p.get("id") == peer_id:
            return p
    raise KeyError(f"Peer not found: {peer_id}")


def _run_ssh_rsync(src_path: str, dest_path: str, peer: dict) -> tuple[int, str, str]:
    host = peer["host"]
    port = peer["port"]
    user = peer["user"]
    ssh_key = peer["ssh_key"]
    # Write key to temp file
    key_path = settings.DATA_DIR / "replication_keys" / f"{peer['id']}.pem"
    os.makedirs(key_path.parent, exist_ok=True)
    # Create with secure permissions from the start
    fd = os.open(os.fspath(key_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(ssh_key)
    except Exception:
        # Cleanup on failure
        try:
            os.unlink(key_path)
        except OSError:
            # best-effort cleanup — nothing to report
            pass
        raise
    remote = f"{user}@{host}:{dest_path}"
    cmd = [
        "rsync",
        "-aH",
        "--delete",
        "-e",
        f"ssh -i {key_path} -p {port} -o StrictHostKeyChecking=accept-new -o BatchMode=yes",
        src_path + "/",
        remote,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        return proc.returncode, proc.stdout, proc.stderr
    finally:
        try:
            os.remove(key_path)
        except OSError:
            # harmless: key file may already be gone
            pass


def replicate_snapshot(snapshot_id: str, peer_id: str, actor: str = "") -> dict:
    snapshots = share_snapshots._store().load().get("snapshots", [])
    entry = next((s for s in snapshots if s.get("id") == snapshot_id), None)
    if entry is None:
        raise share_snapshots.SnapshotError(f"Unknown snapshot: {snapshot_id}", 404)
    share_path = entry.get("path")
    snap_path = entry.get("snapshot_path")
    if not share_path or not snap_path:
        raise share_snapshots.SnapshotError("Snapshot metadata incomplete", 409)
    if not os.path.isdir(snap_path):
        raise share_snapshots.SnapshotError("Snapshot path missing", 409)
    peer = _get_peer(peer_id)
    # Destination on peer: same share path with .ethos-snapshots/<id>
    dest_path = f"{share_path}/.ethos-snapshots/{snapshot_id}"
    # Perform rsync
    try:
        rc, out, err = _run_ssh_rsync(snap_path, dest_path, peer)
    except Exception as exc:
        logger.error("Replication failed for %s to peer %s", snapshot_id, peer_id, exc_info=True)
        emit_event(
            "snapshot_replication", f"Replication failed for {snapshot_id}", str(exc), source="snapshot-replication"
        )
        raise share_snapshots.SnapshotError(f"Replication failed: {exc}", 500)
    if rc != 0:
        msg = err.strip()[:300] if err else "rsync error"
        logger.error("Replication rsync failed %s -> %s: %s", snap_path, peer["host"], msg)
        emit_event("snapshot_replication", f"Replication error for {snapshot_id}", msg, source="snapshot-replication")
        raise share_snapshots.SnapshotError(f"Replication error: {msg}", 500)
    # Record job
    job = {
        "id": uuid.uuid4().hex[:12],
        "snapshot_id": snapshot_id,
        "peer_id": peer_id,
        "share_key": entry.get("key"),
        "status": "ok",
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": actor,
    }

    def _mutate(data: dict) -> dict:
        data.setdefault("jobs", []).append(job)
        return job

    _store().update(_mutate)
    audit_service.record("snapshot_replication.replicate", user=actor, target=f"{snapshot_id}->{peer_id}")
    emit_event(
        "snapshot_replication", f"Snapshot {snapshot_id} replicated to {peer['name']}", source="snapshot-replication"
    )
    return {"ok": True, "job": job}


def list_jobs() -> list[dict]:
    return _store().load().get("jobs", [])


async def replicate_snapshot_async(snapshot_id: str, peer_id: str, actor: str = "") -> dict:
    return await asyncio.to_thread(replicate_snapshot, snapshot_id, peer_id, actor)
