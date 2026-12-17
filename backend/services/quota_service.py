"""Per-user storage quotas — policy store, usage accounting and write checks.

Ticket #156 (split from #151 F-14). Decisions copied from the parent: no
quotas for ``/mnt``/``/media`` volumes, no per-folder quotas, and only *new*
writes are blocked — data that already exceeds a quota is never deleted.

Policy lives in ``<DATA_DIR>/quotas.json`` through :mod:`json_store` (a plain
``{username: bytes}`` map; ``users.json`` stays owned by the root account
helper). ``0`` or a missing entry means **unlimited**.

Usage accounting counts everything the account owns inside the quota-scoped
space: its home directory plus its trash namespace (``DATA_DIR/trash/<user>``)
— trashed bytes still belong to the user until purged, so they are included.
Symlinks are never followed, so a link cannot double-count or escape the walk.

Enforcement counts bytes against the **owner of the write target**: an admin
uploading into another account's home consumes that account's quota. Paths
outside ``/home`` (shared mounts) have no owner and are never quota-checked.
"""

import logging
import os
import stat

from backend.config import settings
from backend.services import json_store, path_scope, trash_service

logger = logging.getLogger("ethos-nas.services.quota_service")

# Upper bound for a stored quota — keeps a typo (e.g. petabytes) from silently
# becoming "unlimited" in the UI while still allowing very large limits.
_MAX_QUOTA_BYTES = 1024**5  # 1 PiB


class QuotaExceededError(Exception):
    """A write would push the target owner over its quota.

    Routers translate this into HTTP 413 with :attr:`detail`.
    """

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _store():
    return json_store.get(settings.DATA_DIR / "quotas.json", dict, version=1)


def get_quota(username: str) -> int:
    """Quota in bytes for *username*; ``0`` means unlimited."""
    if not username:
        return 0
    data = _store().load()
    try:
        return max(0, int(data.get(str(username), 0)))
    except (TypeError, ValueError):
        logger.error("Corrupt quota entry for %s in quotas.json — treating as unlimited", username)
        return 0


def all_quotas() -> dict[str, int]:
    """Every stored quota (only entries with an explicit limit)."""
    data = _store().load()
    out: dict[str, int] = {}
    for name, value in data.items():
        try:
            quota = max(0, int(value))
        except (TypeError, ValueError):
            logger.error("Corrupt quota entry for %s in quotas.json — skipping", name)
            continue
        if quota > 0:
            out[str(name)] = quota
    return out


def set_quota(username: str, quota_bytes: int, actor: str = "") -> int:
    """Validate and persist the quota for *username*. Returns the stored bytes."""
    name = str(username or "").strip()
    if not name or os.sep in name or (os.altsep and os.altsep in name):
        raise ValueError("Invalid username for a quota")
    if isinstance(quota_bytes, bool) or not isinstance(quota_bytes, int):
        raise ValueError("Quota must be an integer number of bytes")
    if quota_bytes < 0:
        raise ValueError("Quota cannot be negative")
    if quota_bytes > _MAX_QUOTA_BYTES:
        raise ValueError(f"Quota cannot exceed {_MAX_QUOTA_BYTES} bytes (1 PiB)")

    def _mutate(data: dict) -> int:
        if quota_bytes == 0:
            data.pop(name, None)  # 0 = unlimited → no entry needed
        else:
            data[name] = quota_bytes
        return quota_bytes

    stored = _store().update(_mutate)
    logger.info("Quota for %s set to %d bytes by %s", name, stored, actor or "unknown")
    return stored


def owner_of_path(path: str) -> str | None:
    """The account whose quota a write to *path* consumes, or ``None``.

    Only paths under a user's home directory are quota-scoped (decisions from
    #151: no ``/mnt``/``/media`` quotas). The home is resolved through
    :func:`path_scope.home_dir` so accounts with a custom home still match.
    """
    if not path:
        return None
    try:
        real = os.path.realpath(str(path))
    except OSError:
        return None
    prefix = path_scope.HOME_PREFIX.rstrip(os.sep) or path_scope.HOME_PREFIX
    if not _under(real, prefix):
        return None
    rest = real[len(prefix) :].strip(os.sep)
    if not rest:
        return None  # the /home root itself belongs to nobody
    username = rest.split(os.sep)[0]
    home = path_scope.home_dir(username)
    if home and _under(real, home):
        return username
    return None


def _dir_size(root: str) -> int:
    """Total size of regular files under *root*; symlinks are not followed."""
    total = 0
    for walk_root, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            candidate = os.path.join(walk_root, name)
            try:
                file_stat = os.lstat(candidate)
            except OSError:
                continue
            if stat.S_ISREG(file_stat.st_mode):
                total += file_stat.st_size
    return total


def usage(username: str) -> int:
    """Bytes the account currently consumes: home directory + trash namespace."""
    if not username:
        return 0
    total = 0
    home = path_scope.home_dir(username)
    if home and os.path.isdir(home):
        total += _dir_size(home)
    try:
        trash_dir = trash_service.namespace_dir(username)
        if trash_dir.is_dir():
            total += _dir_size(str(trash_dir))
    except Exception:  # noqa: BLE001 — a broken trash namespace must not hide home usage
        logger.error("Trash namespace for %s could not be read while accounting usage", username, exc_info=True)
    return total


def exceeded_message(username: str, used: int, additional: int = 0) -> str:
    """Human-readable 413 detail shared by every enforcement point."""
    limit = get_quota(username)
    parts = [f"Storage quota exceeded for {username}"]
    if limit:
        parts.append(f"limit {_human(limit)}")
    if used or additional:
        incoming = f"{_human(used)} used"
        if additional:
            incoming += f" + {_human(additional)} new"
        parts.append(incoming)
    return "; ".join(parts) + " — free space or ask an admin to raise the quota."


def _human(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def check_write(username: str, additional_bytes: int = 0) -> None:
    """Raise :class:`QuotaExceededError` unless the write fits the quota."""
    limit = get_quota(username)
    if not limit:
        return  # unlimited
    used = usage(username)
    if used + max(0, int(additional_bytes)) > limit:
        logger.warning(
            "Quota enforcement blocked a write for %s: %d + %d of %d bytes",
            username,
            used,
            additional_bytes,
            limit,
        )
        raise QuotaExceededError(exceeded_message(username, used, additional_bytes))


def enforce_path(path: str, additional_bytes: int = 0) -> None:
    """Quota-check a write to *path* against the owner of its target location.

    Paths outside any user home (``/mnt``, ``/media``, system paths) have no
    quota owner and pass through. Used by upload/copy/move/chunked endpoints
    **after** ``path_scope.sanitize()`` — never instead of it.
    """
    owner = owner_of_path(path)
    if owner:
        check_write(owner, additional_bytes)


def _under(path: str, root: str) -> bool:
    root = root.rstrip(os.sep) or root
    return path == root or path.startswith(root + os.sep)
