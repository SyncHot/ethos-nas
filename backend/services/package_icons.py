"""Proxy remote package icons through the core backend.

The v2.56.3 security headers ship a strict CSP (``img-src 'self' data: blob:``),
which blocks the ``raw.githubusercontent.com`` icons that community packages
declare via ``icon_url``. Rather than loosening the CSP, the core fetches those
icons server-side, caches them on disk and serves them from ``'self'`` through
``GET /api/packages/icon``.

Only absolute HTTPS URLs on an allow-listed raw-content host with a known image
extension are proxied; every fetch reuses ``package_repo.validate_url`` (SSRF
guards, private-address block) plus a hard size cap and redirect re-validation.
"""

import hashlib
import logging
import time
import urllib.parse
from pathlib import Path

from backend.config import settings
from backend.services.package_repo import PackageError, get_bytes

logger = logging.getLogger("ethos-nas.services.package_icons")

# Hosts whose raw content may be proxied. Package indexes live on GitHub raw;
# anything else is refused so the endpoint can never become an open fetcher.
ALLOWED_ICON_HOSTS = {"raw.githubusercontent.com"}

MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_URL_LENGTH = 500
CACHE_TTL_SECONDS = 7 * 24 * 3600
CACHE_CONTROL = f"public, max-age={CACHE_TTL_SECONDS}"

_CONTENT_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_PROXY_PREFIX = "/api/packages/icon?url="


def icon_proxy_url(value) -> str:
    """Rewrite an allowed remote icon URL to the local proxy path.

    Returns ``""`` for anything that is not an allow-listed HTTPS image URL, so
    callers can fall back to the emoji/letter icon like before.
    """
    url = str(value or "").strip()
    if not url.startswith("https://") or len(url) > MAX_URL_LENGTH:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if (parsed.hostname or "").lower() not in ALLOWED_ICON_HOSTS:
        return ""
    ext = Path(parsed.path).suffix.lower()
    if ext not in _CONTENT_TYPES:
        return ""
    return _PROXY_PREFIX + urllib.parse.quote(url, safe="")


def _cache_dir() -> Path:
    directory = settings.DATA_DIR / "cache" / "package-icons"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return _cache_dir() / f"{digest}{ext}"


def fetch_icon(url: str) -> tuple[bytes, str]:
    """Return ``(bytes, content_type)`` for an allow-listed icon URL.

    Serves from the disk cache when fresh; otherwise fetches through
    ``package_repo.get_bytes`` (SSRF-validated, size-capped) and caches it.
    Raises ``PackageError`` on anything refused or unfetchable.
    """
    url = str(url or "").strip()
    proxied = icon_proxy_url(url)
    if not proxied:
        raise PackageError("Icon URL is not an allowed HTTPS image URL", 400)

    cached = _cache_path(url)
    try:
        stat = cached.stat()
        if time.time() - stat.st_mtime < CACHE_TTL_SECONDS and stat.st_size > 0:
            return cached.read_bytes(), _CONTENT_TYPES[cached.suffix]
    except OSError:
        # Cache miss or unreadable cache entry — harmless: fall through and
        # re-fetch the icon from the network below.
        pass

    data = get_bytes(url, MAX_ICON_BYTES)
    content_type = _CONTENT_TYPES[Path(urllib.parse.urlsplit(url).path).suffix.lower()]
    # SVGs are served as image/svg+xml from 'self'; the CSP has no script-src
    # gap for them because <img> never executes SVG script content.
    try:
        cached.write_bytes(data)
    except OSError as exc:  # cache is best-effort; the icon still serves
        logger.warning("Could not cache package icon %s: %s", url, exc)
    return data, content_type
