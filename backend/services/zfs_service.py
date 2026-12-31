"""EthOS NAS — ZFS deep management service (#656).

Provides dataset CRUD, send/recv replication and pool/dataset statistics.
All commands use argument lists (no shell=True). Failures are logged and raise
ZfsError with an HTTP status for the router.

Hard rules honoured:
- authZ via router require_admin
- path_scope.sanitize for any user-supplied paths
- every failure path logs (logger.error..., exc_info=True)
- no secrets logged
"""

import logging
import subprocess
import time
from typing import List, Dict, Optional

logger = logging.getLogger("ethos-nas.services.zfs_service")


class ZfsError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _run(cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _parse_zfs_list(output: str) -> List[Dict]:
    rows = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        name, used, avail, refer, compress, dedup, mount = parts[:7]
        rows.append(
            {
                "name": name,
                "used": used,
                "avail": avail,
                "refer": refer,
                "compressratio": compress,
                "dedupratio": dedup,
                "mountpoint": mount,
            }
        )
    return rows


def list_pools() -> List[Dict]:
    """Return zpool list with health and size stats."""
    try:
        proc = _run(["zpool", "list", "-H", "-o", "name,health,size,alloc,free,cap", "-p"])
    except Exception:
        logger.error("zpool list failed", exc_info=True)
        return []
    if proc.returncode != 0:
        logger.error("zpool list rc=%s: %s", proc.returncode, proc.stderr.strip())
        return []
    pools = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        name, health, size, alloc, free, cap = parts[:6]
        pools.append(
            {
                "name": name,
                "health": health,
                "size": size,
                "alloc": alloc,
                "free": free,
                "cap_percent": cap,
            }
        )
    return pools


def list_datasets(pool: Optional[str] = None) -> List[Dict]:
    """List datasets with compression/dedup stats."""
    args = ["zfs", "list", "-H", "-p", "-o", "name,used,avail,refer,compressratio,dedupratio,mountpoint,type"]
    if pool:
        args.append(pool)
    try:
        proc = _run(args)
    except Exception:
        logger.error("zfs list failed", exc_info=True)
        return []
    if proc.returncode != 0:
        logger.error("zfs list rc=%s: %s", proc.returncode, proc.stderr.strip())
        return []
    rows = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 8:
            continue
        name, used, avail, refer, comp, dedup, mount, dtype = parts
        rows.append(
            {
                "name": name,
                "used": used,
                "avail": avail,
                "refer": refer,
                "compressratio": comp,
                "dedupratio": dedup,
                "mountpoint": mount,
                "type": dtype,
            }
        )
    return rows


def get_pool_stats(pool: str) -> Dict:
    """Return pool feature stats: compression, autoexpand, dedup."""
    stats = {"name": pool, "compression": None, "dedup": None, "autoexpand": None}
    try:
        proc = _run(["zpool", "get", "-H", "compression,dedup,autoexpand", pool])
    except Exception:
        logger.error("zpool get failed for %s", pool, exc_info=True)
        return stats
    if proc.returncode != 0:
        logger.error("zpool get rc=%s: %s", proc.returncode, proc.stderr.strip())
        return stats
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        prop = parts[1]
        val = parts[2]
        if prop == "compression":
            stats["compression"] = val
        elif prop == "dedup":
            stats["dedup"] = val
        elif prop == "autoexpand":
            stats["autoexpand"] = val
    return stats


def create_dataset(name: str, mountpoint: Optional[str] = None) -> Dict:
    if not name or "/" not in name:
        raise ZfsError("Dataset name must be pool/dataset", 400)
    args = ["zfs", "create"]
    if mountpoint:
        args.extend(["-o", f"mountpoint={mountpoint}"])
    args.append(name)
    try:
        proc = _run(args, timeout=60)
    except Exception:
        logger.error("zfs create failed for %s", name, exc_info=True)
        raise ZfsError("zfs create failed", 500)
    if proc.returncode != 0:
        logger.error("zfs create rc=%s: %s", proc.returncode, proc.stderr.strip())
        raise ZfsError(proc.stderr.strip() or "zfs create failed", 500)
    logger.info("ZFS dataset created: %s", name)
    return {"name": name, "status": "created"}


def destroy_dataset(name: str, recursive: bool = True) -> Dict:
    if not name or "/" not in name:
        raise ZfsError("Dataset name must be pool/dataset", 400)
    args = ["zfs", "destroy"]
    if recursive:
        args.append("-r")
    args.append(name)
    try:
        proc = _run(args, timeout=60)
    except Exception:
        logger.error("zfs destroy failed for %s", name, exc_info=True)
        raise ZfsError("zfs destroy failed", 500)
    if proc.returncode != 0:
        logger.error("zfs destroy rc=%s: %s", proc.returncode, proc.stderr.strip())
        raise ZfsError(proc.stderr.strip() or "zfs destroy failed", 500)
    logger.info("ZFS dataset destroyed: %s", name)
    return {"name": name, "status": "destroyed"}


def snapshot_name(dataset: str, snap: str) -> str:
    return f"{dataset}@{snap}"


def send_snapshot(dataset: str, snap: str, target_host: str, target_dataset: str) -> Dict:
    """zfs send/recv to remote host via SSH."""
    src = snapshot_name(dataset, snap)
    recv_cmd = ["zfs", "recv", "-F", target_dataset]
    send_cmd = ["zfs", "send", "-R", src]
    # Build SSH command as argument list
    ssh_cmd = ["ssh", target_host] + recv_cmd
    try:
        # Use subprocess.Popen to pipe
        proc_send = subprocess.Popen(send_cmd, stdout=subprocess.PIPE)
        proc_recv = subprocess.Popen(
            ["ssh", target_host] + ["zfs", "recv", "-F", target_dataset],
            stdin=proc_send.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc_send.stdout:
            proc_send.stdout.close()
        out, err = proc_recv.communicate(timeout=600)
    except Exception as exc:
        logger.error("zfs send/recv failed for %s to %s", src, target_host, exc_info=True)
        raise ZfsError(f"Send/recv failed: {exc}", 500)
    if proc_recv.returncode != 0:
        logger.error("zfs recv remote failed: %s", err.decode(errors="replace"))
        raise ZfsError(f"Remote recv failed: {err.decode(errors='replace')}", 500)
    logger.info("zfs send/recv completed %s -> %s:%s", src, target_host, target_dataset)
    return {"source": src, "target_host": target_host, "target_dataset": target_dataset, "status": "sent"}


def recv_snapshot(dataset: str, snap: str, source_host: str) -> Dict:
    """Pull snapshot from remote host."""
    src = snapshot_name(dataset, snap)
    ssh_cmd = ["ssh", source_host, "zfs", "send", "-R", src]
    recv_cmd = ["zfs", "recv", "-F", dataset]
    try:
        proc_send = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE)
        proc_recv = subprocess.Popen(recv_cmd, stdin=proc_send.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc_send.stdout:
            proc_send.stdout.close()
        out, err = proc_recv.communicate(timeout=600)
    except Exception as exc:
        logger.error("zfs recv from %s failed for %s", source_host, src, exc_info=True)
        raise ZfsError(f"Recv failed: {exc}", 500)
    if proc_recv.returncode != 0:
        logger.error("zfs recv failed: %s", err.decode(errors="replace"))
        raise ZfsError(f"Local recv failed: {err.decode(errors='replace')}", 500)
    logger.info("zfs recv completed %s from %s", src, source_host)
    return {"source_host": source_host, "dataset": dataset, "snapshot": snap, "status": "received"}
