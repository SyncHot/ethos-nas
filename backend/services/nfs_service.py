"""EthOS NAS — NFS Export Management Service

Manages EthOS-managed NFS exports inside ``/etc/exports``.

Design (mirrors ``shares_service.py`` for Samba):

- The EthOS-managed block lives between two sentinel comments; every other
  line in ``/etc/exports`` (foreign/admin hand-written entries) is preserved
  byte-for-byte on rewrite.
- The export list itself is stored in a versioned JSON store
  (``nfs_exports.json``); disabled exports stay in the store but are omitted
  from the rendered file, so ``exportfs -r`` unexports them.
- Writes go direct first and fall back to ``sudo -n tee /etc/exports``
  (the NOPASSWD rule is installed by ``setup_scripts/setup_service.sh``).
- Applying runs ``exportfs -r``; a failed apply restores the previous file
  content and re-applies, so a bad change can never wedge the host exports.

Validation is the NFS equivalent of Samba's ``testparm`` gate: every client
spec must match a strict token regex (no whitespace, quotes, backslashes or
control characters can ever reach ``/etc/exports``), and export paths must be
existing absolute directories without whitespace (the exports format is
whitespace-delimited and cannot represent spaces safely).
"""

import logging
import os
import re
import shutil
import subprocess
import uuid
from typing import Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.nfs_service")

EXPORTS_FILE = "/etc/exports"
BLOCK_BEGIN = "# ETHOS-NFS:BEGIN (managed by EthOS NAS — edits inside are overwritten)"
BLOCK_END = "# ETHOS-NFS:END"

# Client specs: host/CIDR/wildcard/netgroup (@name) with an optional (options)
# group. Anything outside this alphabet is refused so nothing can inject new
# export lines, options separators or shell metacharacters into /etc/exports.
_CLIENT_RE = re.compile(r"^@?[A-Za-z0-9*?.:_/-]{1,255}(?:\([A-Za-z0-9_,=\-]{1,255}\))?$")


def _migrate_nfs_exports(from_version: int, to_version: int, data):
    if not isinstance(data, dict):
        return {"exports": []}
    exports = data.get("exports")
    if not isinstance(exports, list):
        exports = []
    migrated = []
    for exp in exports:
        if not isinstance(exp, dict):
            continue
        new_exp = dict(exp)
        new_exp.setdefault("sec", "sys")
        new_exp.setdefault("v4_enabled", False)
        new_exp.setdefault("v4_fsid", None)
        migrated.append(new_exp)
    data["exports"] = migrated
    return data
_STORE = json_store.get(
    settings.DATA_DIR / "nfs_exports.json",
    lambda: {"exports": []},
    version=2,
    mode=0o660,
    migrate=_migrate_nfs_exports,
)


class NfsUnavailable(RuntimeError):
    """NFS server tooling is not installed — nothing can be applied.

    Carries an operator-facing message with the exact install command so the
    router can answer 503 instead of leaking a raw ``[Errno 2]``.
    """

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class NfsValidationError(ValueError):
    """Malformed request input (bad path/client spec) — the router maps it to 400,
    while a plain :class:`ValueError` from lookups stays a 404."""


def _find_tool(name: str) -> Optional[str]:
    """Locate an NFS tool even when the service PATH omits /usr/sbin."""
    found = shutil.which(name)
    if found:
        return found
    for directory in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        candidate = os.path.join(directory, name)
        try:
            executable = os.access(candidate, os.X_OK)
        except OSError:  # pragma: no cover — defensive; os.access does not raise on missing paths
            executable = False
        if executable:
            return candidate
    return None


def _nfs_status() -> dict:
    """Probe the host for NFS server tooling before doing anything else."""
    # Modern nfs-kernel-server ships no standalone `nfsd` binary (the server
    # is a kernel thread driven by rpc.nfsd), so only these two are required.
    missing = [tool for tool in ("exportfs", "rpc.nfsd") if not _find_tool(tool)]
    kernel_ready = os.path.exists("/proc/fs/nfsd")
    return {
        "installed": not missing,
        "kernel_ready": kernel_ready,
        "missing_tools": missing,
        "install_hint": "sudo apt install nfs-kernel-server",
    }


def require_nfs() -> dict:
    """Raise :class:`NfsUnavailable` when the NFS server is missing; else its state."""
    status = _nfs_status()
    if not status["installed"]:
        tools = ", ".join(status["missing_tools"]) or "exportfs"
        logger.error("NFS server tooling is not installed (missing: %s)", tools)
        raise NfsUnavailable(
            f"NFS server is not installed on this host (missing: {tools}). "
            f"Run `{status['install_hint']}` on the NAS, then retry."
        )
    return status


def _validate_export_path(path: str) -> str:
    """Export paths must be existing absolute directories without whitespace."""
    if not isinstance(path, str) or not path or not path.startswith("/"):
        raise NfsValidationError("Export path must be an absolute directory path")
    if any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in path):
        raise NfsValidationError(
            "Export path must not contain whitespace or control characters "
            "(the NFS exports format is whitespace-delimited)"
        )
    if not os.path.isdir(path):
        raise NfsValidationError(f"Path is not an existing directory: {path}")
    return path


def _validate_clients(clients: list[str]) -> list[str]:
    """Validate every client spec token; refuse anything that could corrupt the file."""
    if not isinstance(clients, list) or not clients:
        raise NfsValidationError("At least one NFS client is required")
    if len(clients) > 64:
        raise NfsValidationError("An export can have at most 64 client entries")
    cleaned = []
    for client in clients:
        if not isinstance(client, str) or not _CLIENT_RE.match(client):
            raise NfsValidationError(f"Invalid NFS client spec: {client!r}")
        cleaned.append(client)
    return list(dict.fromkeys(cleaned))


def _load_exports() -> list[dict]:
    data = _STORE.load()
    exports = data.get("exports") if isinstance(data, dict) else None
    return exports if isinstance(exports, list) else []


def _save_exports(exports: list[dict]) -> None:
    def _apply(data):
        if not isinstance(data, dict):
            data = {}
        data["exports"] = exports
        return data

    _STORE.update(_apply)


def get_exports() -> list[dict]:
    """List all EthOS-managed NFS exports (enabled and disabled)."""
    return sorted(_load_exports(), key=lambda item: item.get("path", ""))


def _render_block(exports: list[dict]) -> str:
    """Render the sentinel-delimited block; disabled exports are omitted."""
    lines = [BLOCK_BEGIN]
    for export in exports:
        if not export.get("enabled", True):
            continue
        path = export["path"]
        clients_raw = export.get("clients") or []
        sec = export.get("sec", "sys")
        v4_enabled = export.get("v4_enabled", False)
        merged_clients = []
        for client_spec in clients_raw:
            if '(' in client_spec and client_spec.endswith(')'):
                idx = client_spec.index('(')
                host = client_spec[:idx]
                existing_opts = client_spec[idx+1:-1]
            else:
                host = client_spec
                existing_opts = ""
            if not re.match(r"^[@A-Za-z0-9*?.:_/-]+$", host):
                merged_clients.append(client_spec)
                continue
            opts_list = existing_opts.split(",") if existing_opts else []
            sec_opt = f"sec={sec}"
            if sec != "sys" and sec_opt not in opts_list:
                opts_list.append(sec_opt)
            if v4_enabled:
                fsid_val = export.get("v4_fsid") or "0"
                for extra in [f"fsid={fsid_val}", "nohide"]:
                    if extra not in opts_list:
                        opts_list.append(extra)
            merged = f"{host}({','.join(o for o in opts_list if o)})" if opts_list else host
            merged_clients.append(merged)
        line = f"{path} {' '.join(merged_clients)}".rstrip()
        lines.append(line)
    lines.append(BLOCK_END)
    return "\n".join(lines)


def _strip_block(content: str) -> str:
    """Remove a previously rendered EthOS block, keeping foreign content."""
    if BLOCK_BEGIN not in content:
        return content
    head, _, rest = content.partition(BLOCK_BEGIN)
    _, sep, tail = rest.partition(BLOCK_END)
    if not sep:
        # Unterminated block (hand-edited file) — drop everything after BEGIN.
        return head
    return head + tail


def render_exports_content(exports: list[dict], existing: Optional[str] = None) -> str:
    """Full ``/etc/exports`` content: foreign lines preserved + EthOS block."""
    if existing is None:
        try:
            with open(EXPORTS_FILE, encoding="utf-8") as source:
                existing = source.read()
        except FileNotFoundError:
            existing = ""
        except OSError as exc:
            logger.error("Cannot read %s before rendering", EXPORTS_FILE, exc_info=True)
            raise RuntimeError("Cannot read the current NFS exports file") from None
    foreign = _strip_block(existing).strip("\n")
    block = _render_block(exports)
    parts = [part for part in (foreign, block) if part]
    return "\n".join(parts) + "\n"


def _write_exports_content(content: str) -> None:
    """Write raw exports content using the direct-write / sudo-tee paths."""
    try:
        with open(EXPORTS_FILE + ".tmp", "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(EXPORTS_FILE + ".tmp", EXPORTS_FILE)
        logger.info("NFS exports written to %s (direct)", EXPORTS_FILE)
        return
    except PermissionError:
        pass  # Fall through to sudo tee
    except OSError as exc:
        logger.error("Cannot write %s directly", EXPORTS_FILE, exc_info=True)
        raise

    try:
        result = subprocess.run(
            ["sudo", "-n", "tee", EXPORTS_FILE],
            input=content,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            logger.error("sudo tee failed to write %s: %s", EXPORTS_FILE, result.stderr)
            raise PermissionError(
                f"Cannot write {EXPORTS_FILE}. Run setup_scripts/setup_service.sh as root "
                "to install the NOPASSWD rules."
            )
        logger.info("NFS exports written to %s via sudo tee", EXPORTS_FILE)
    except FileNotFoundError:
        raise RuntimeError("sudo not found — cannot write NFS exports") from None


def _apply_exports() -> None:
    """Re-read /etc/exports into the running kernel NFS server."""
    exportfs = _find_tool("exportfs") or "exportfs"
    commands = ([exportfs, "-r"], ["sudo", "-n", exportfs, "-r"])
    last_error: Optional[Exception] = None
    for command in commands:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            last_error = exc
            logger.error("exportfs apply failed (command=%s)", command, exc_info=True)
            continue
        if result.returncode == 0:
            logger.info("NFS exports reloaded (exportfs -r)")
            return
        last_error = RuntimeError((result.stderr or result.stdout).strip() or "exportfs -r failed")
        logger.error("exportfs -r rejected the change: %s", last_error)
    raise RuntimeError(f"NFS exports were not applied: {last_error}")


def _apply_change(mutator) -> dict:
    """Apply *mutator* to the export list, write the file, reload, roll back on failure."""
    require_nfs()
    exports = _load_exports()
    updated = mutator(exports)

    try:
        with open(EXPORTS_FILE, encoding="utf-8") as source:
            previous = source.read()
    except FileNotFoundError:
        previous = ""
    except OSError as exc:
        logger.error("Cannot snapshot %s before update", EXPORTS_FILE, exc_info=True)
        raise RuntimeError("Cannot safely update NFS exports") from None

    content = render_exports_content(updated, existing=previous)
    _write_exports_content(content)
    try:
        _apply_exports()
    except Exception:
        logger.error("NFS export apply failed; restoring prior exports state", exc_info=True)
        try:
            _write_exports_content(previous)
            _apply_exports()
        except Exception:
            logger.error("Failed to restore previous NFS exports", exc_info=True)
            raise RuntimeError("NFS export change failed and the previous state could not be restored") from None
        raise RuntimeError("NFS export change failed; the previous state was restored") from None

    _save_exports(updated)
    return {"exports": updated}


def add_export(path: str, clients: list[str], enabled: bool = True, sec: str = "sys", v4_enabled: bool = False, v4_fsid: str | None = None) -> dict:
    """Add a new EthOS-managed NFS export."""
    path = _validate_export_path(path)
    clients = _validate_clients(clients)

    def _mutate(exports: list[dict]) -> list[dict]:
        if any(item.get("path") == path for item in exports):
            raise ValueError(f"An export for '{path}' already exists")
        exports.append(
            {
                "id": uuid.uuid4().hex[:12],
                "path": path,
                "clients": clients,
                "enabled": bool(enabled),
                "sec": sec,
                "v4_enabled": bool(v4_enabled),
                "v4_fsid": v4_fsid,
            }
        )
        return exports

    _apply_change(_mutate)
    return {"path": path, "status": "added"}


def update_export(export_id: str, clients: Optional[list[str]] = None, enabled: Optional[bool] = None, sec: Optional[str] = None, v4_enabled: Optional[bool] = None, v4_fsid: Optional[str] = None) -> dict:
    """Update an existing export's client list and/or enabled flag."""
    if clients is not None:
        clients = _validate_clients(clients)

    def _mutate(exports: list[dict]) -> list[dict]:
        for item in exports:
            if item.get("id") == export_id:
                if clients is not None:
                    item["clients"] = clients
                if enabled is not None:
                    item["enabled"] = bool(enabled)
                if sec is not None:
                    item["sec"] = sec
                if v4_enabled is not None:
                    item["v4_enabled"] = bool(v4_enabled)
                if v4_fsid is not None:
                    item["v4_fsid"] = v4_fsid
                return exports
        raise ValueError(f"NFS export '{export_id}' not found")

    _apply_change(_mutate)
    return {"id": export_id, "status": "updated"}


def delete_export(export_id: str) -> dict:
    """Remove an EthOS-managed NFS export entirely."""

    def _mutate(exports: list[dict]) -> list[dict]:
        for index, item in enumerate(exports):
            if item.get("id") == export_id:
                exports.pop(index)
                return exports
        raise ValueError(f"NFS export '{export_id}' not found")

    _apply_change(_mutate)
    return {"id": export_id, "status": "deleted"}


def get_status() -> dict:
    """NFS server status (tooling, kernel, service unit) for the UI."""
    nfs = _nfs_status()
    active = False
    for unit in ("nfs-kernel-server", "nfs-server"):
        try:
            state = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if state.stdout.strip() == "active":
                active = True
                break
        except (FileNotFoundError, subprocess.TimeoutExpired):
            logger.warning("Could not read NFS active state (unit=%s)", unit, exc_info=True)
    return {
        "nfs_installed": nfs["installed"],
        "kernel_ready": nfs["kernel_ready"],
        "missing_tools": nfs["missing_tools"],
        "install_hint": nfs["install_hint"],
        "active": active,
        "config_path": EXPORTS_FILE if os.path.exists(EXPORTS_FILE) else None,
    }


def install_server() -> dict:
    """Install the NFS server host package through the privileged helper (#357).

    Idempotent by design: when ``exportfs``/``rpc.nfsd`` are already present
    nothing runs at all — no apt, no service restart, no sudoers change (the
    rules themselves come from ``setup_scripts/setup_service.sh``, one per
    (action, id)). After a real install ``exportfs -r`` re-reads
    /etc/exports into the kernel so pre-existing entries go live immediately.

    Raises :class:`~backend.services.package_schema.PackageError` when the
    helper is unavailable or the install fails; the router maps that to HTTP.
    """
    from backend.services import system_deps

    if _nfs_status()["installed"]:
        return {"ok": True, "already_installed": True, "status": get_status()}

    system_deps.install("nfs-kernel-server")
    reloaded = True
    try:
        _apply_exports()
    except RuntimeError as exc:
        # The server is installed; a failed reload only means /etc/exports was
        # not (re-)read into the kernel — the card re-validates either way.
        logger.error("NFS server installed but exportfs -r failed: %s", exc)
        reloaded = False
    return {
        "ok": True,
        "already_installed": False,
        "exports_reloaded": reloaded,
        "status": get_status(),
    }
