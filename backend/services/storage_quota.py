"""Per-shared-folder storage quotas — policy store, usage and write checks.

Ticket #451 (Feature Parity 1/5, DSM shared-folder quota). A *shared folder*
is a top-level directory under the shared roots (:data:`path_scope.SHARED_ROOTS`
— ``/mnt`` and ``/media``); user homes keep their own per-account quota in
:mod:`quota_service` (#156) and are never part of this store.

Quota keys are ``<root-name>/<folder>``, e.g. ``mnt/data`` or ``media/photos``.
Policy lives in ``<DATA_DIR>/storage_quotas.json`` through :mod:`json_store`
(a plain ``{key: bytes}`` map); ``0`` or a missing entry means **unlimited**.

Usage accounting walks the share directory (regular files only, symlinks are
never followed, so a link cannot double-count or escape the walk). The walk
cost grows with the share size — fine for the admin Storage view and the
upload-time checks, which run in worker threads.

Enforcement mirrors :mod:`quota_service`: only *new* writes are blocked — data
that already exceeds a limit is never deleted. Routers translate
:class:`ShareQuotaExceededError` into HTTP **409** (the per-user quota keeps
its 413; the ticket asks for a distinct, conflict-style status here).
"""

import logging
import os
import stat

from backend.config import settings
from backend.services import json_store, path_scope

logger = logging.getLogger("ethos-nas.services.storage_quota")

# Upper bound for a stored quota — keeps a typo (e.g. petabytes) from silently
# becoming "unlimited" in the UI while still allowing very large limits.
_MAX_QUOTA_BYTES = 1024**5  # 1 PiB


class ShareQuotaExceededError(Exception):
    """A write would push a shared folder over its quota.

    Routers translate this into HTTP 409 with :attr:`detail`.
    """

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def share_roots() -> tuple[str, ...]:
    """Roots that hold shared folders (#451). Tests may patch this."""
    return path_scope.SHARED_ROOTS


def _store():
    return json_store.get(settings.DATA_DIR / "storage_quotas.json", dict, version=1)


def _root_name(root: str) -> str:
    return os.path.basename(root.rstrip(os.sep)) or root


def _under(path: str, root: str) -> bool:
    root = root.rstrip(os.sep) or root
    return path == root or path.startswith(root + os.sep)


def _split_key(key: str) -> tuple[str, str] | None:
    """Parse ``<root-name>/<folder>`` into (absolute-root, folder), or None."""
    if not key or "/" not in key:
        return None
    root_name, _, folder = key.partition("/")
    if not folder or folder in {".", ".."} or os.sep in folder or (os.altsep and os.altsep in folder):
        return None
    for root in share_roots():
        if _root_name(root) == root_name:
            return root.rstrip(os.sep) or root, folder
    return None


def get_quota(key: str) -> int:
    """Quota in bytes for the shared folder *key*; ``0`` means unlimited."""
    parsed = _split_key(key)
    if not parsed:
        return 0
    data = _store().load()
    try:
        return max(0, int(data.get(str(key), 0)))
    except (TypeError, ValueError):
        logger.error("Corrupt storage quota entry for %s — treating as unlimited", key)
        return 0


def all_quotas() -> dict[str, int]:
    """Every stored share quota (only entries with an explicit limit)."""
    data = _store().load()
    out: dict[str, int] = {}
    for name, value in data.items():
        try:
            quota = max(0, int(value))
        except (TypeError, ValueError):
            logger.error("Corrupt storage quota entry for %s — skipping", name)
            continue
        if quota > 0 and _split_key(str(name)):
            out[str(name)] = quota
    return out


def set_quota(key: str, quota_bytes: int, actor: str = "") -> int:
    """Validate and persist the quota for a shared folder. Returns stored bytes."""
    parsed = _split_key(key)
    if not parsed:
        raise ValueError("Invalid share key — expected '<root>/<folder>' under a shared root")
    root, folder = parsed
    share_dir = os.path.join(root, folder)
    if not os.path.isdir(share_dir):
        raise ValueError(f"Shared folder does not exist: {share_dir}")
    if isinstance(quota_bytes, bool) or not isinstance(quota_bytes, int):
        raise ValueError("Quota must be an integer number of bytes")
    if quota_bytes < 0:
        raise ValueError("Quota cannot be negative")
    if quota_bytes > _MAX_QUOTA_BYTES:
        raise ValueError(f"Quota cannot exceed {_MAX_QUOTA_BYTES} bytes (1 PiB)")

    def _mutate(data: dict) -> int:
        if quota_bytes == 0:
            data.pop(key, None)  # 0 = unlimited → no entry needed
        else:
            data[key] = quota_bytes
        return quota_bytes

    stored = _store().update(_mutate)
    logger.info("Share quota for %s set to %d bytes by %s", key, stored, actor or "unknown")
    return stored


def share_of_path(path: str) -> str | None:
    """The quota key owning *path*, or ``None``.

    Only the first directory level below a shared root is a share; paths at
    the root itself, hidden directories and everything outside the shared
    roots (user homes, system paths) belong to no share.
    """
    if not path:
        return None
    try:
        real = os.path.realpath(str(path))
    except OSError:
        return None
    for root in share_roots():
        rroot = root.rstrip(os.sep) or root
        if not _under(real, rroot):
            continue
        rest = real[len(rroot) :].strip(os.sep)
        if not rest:
            return None  # the shared root itself belongs to no share
        name = rest.split(os.sep)[0]
        if name.startswith("."):
            return None
        return f"{_root_name(rroot)}/{name}"
    return None


def share_dir(key: str) -> str | None:
    """Absolute path of the shared folder *key*, or ``None`` when unknown."""
    parsed = _split_key(key)
    if not parsed:
        return None
    return os.path.join(*parsed)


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


def usage(key: str) -> int:
    """Bytes the shared folder *key* currently consumes."""
    path = share_dir(key)
    if not path or not os.path.isdir(path):
        return 0
    try:
        return _dir_size(path)
    except Exception:  # noqa: BLE001 — an unreadable share must not break the view
        logger.error("Shared folder %s could not be read while accounting usage", key, exc_info=True)
        return 0


def list_shares() -> list[dict]:
    """Every shared folder with usage and quota (admin Storage view).

    One record per top-level directory under each shared root; hidden
    directories and stray files are skipped. ``limit_bytes`` is ``0`` for
    unlimited, ``percent`` is ``None`` then.
    """
    out: list[dict] = []
    for root in share_roots():
        rroot = root.rstrip(os.sep) or root
        try:
            entries = sorted(os.listdir(rroot))
        except OSError:
            continue  # a missing/unreadable shared root simply contributes nothing
        for name in entries:
            if name.startswith("."):
                continue
            path = os.path.join(rroot, name)
            if not os.path.isdir(path):
                continue
            key = f"{_root_name(rroot)}/{name}"
            limit = get_quota(key)
            used = usage(key)
            percent = round(used / limit * 100, 1) if limit else None
            out.append(
                {
                    "key": key,
                    "name": name,
                    "root": rroot,
                    "path": path,
                    "used_bytes": used,
                    "limit_bytes": limit,
                    "percent": percent,
                }
            )
    return out


def exceeded_message(key: str, used: int, additional: int = 0) -> str:
    """Human-readable 409 detail shared by every enforcement point."""
    limit = get_quota(key)
    parts = [f"Share quota exceeded for {key}"]
    if limit:
        parts.append(f"limit {_human(limit)}")
    if used or additional:
        incoming = f"{_human(used)} used"
        if additional:
            incoming += f" + {_human(additional)} new"
        parts.append(incoming)
    return "; ".join(parts) + " — free space or ask an admin to raise the share limit."


def _human(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def check_share(key: str, additional_bytes: int = 0) -> None:
    """Raise :class:`ShareQuotaExceededError` unless the write fits the quota."""
    limit = get_quota(key)
    if not limit:
        return  # unlimited
    used = usage(key)
    if used + max(0, int(additional_bytes)) > limit:
        logger.warning(
            "Share quota enforcement blocked a write for %s: %d + %d of %d bytes",
            key,
            used,
            additional_bytes,
            limit,
        )
        raise ShareQuotaExceededError(exceeded_message(key, used, additional_bytes))


def enforce_path(path: str, additional_bytes: int = 0) -> None:
    """Quota-check a write to *path* against the shared folder that owns it.

    Paths outside any shared root (user homes, system paths) have no share
    quota and pass through. Used by upload/copy/move endpoints **after**
    ``path_scope.sanitize()`` — never instead of it.
    """
    key = share_of_path(path)
    if key:
        check_share(key, additional_bytes)
