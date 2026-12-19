"""Downloads — URL and destination helpers (TODO.md P2-01).

Everything a user (or a provider) can put into a download: scheme validation,
premium-hoster detection, the default file name, the destination that never
overwrites an existing file, and the two guards that keep attacker-controlled
paths and hosts from escaping — ``safe_join`` (torrent metadata paths) and
``is_blocked_ip`` (internal-network proxy protection).

Pure functions only; the router keeps the HTTP error mapping and the admin
exemption for private targets.
"""

import ipaddress
import logging
import os
import re
import urllib.parse

from backend.services import download_hosters

logger = logging.getLogger("ethos-nas.services.download_urls")

#: Plain web links and FTP may enter the engine (ftp/ftps run the built-in
#: transfer engine; see services/download_ftp.py, ethos-nas#168).
ALLOWED_SCHEMES = {"http", "https", "ftp", "ftps"}

#: Links from these hosts are routed through the configured debrid provider;
#: any other http(s) URL is downloaded directly by the built-in engine.
FILE_HOSTERS = {
    "rapidgator.net",
    "mega.nz",
    "mediafire.com",
    "1fichier.com",
    "uptobox.com",
    "uploadever.com",
    "filefactory.com",
    "depositfiles.com",
    "filer.net",
    "gigapeta.com",
    "krakenfiles.com",
    "pixeldrain.com",
    "1024terabytes.com",
    "turbobit.net",
    "nowvideo.sx",
    "doodstream.com",
    "vidhide.com",
    "ok.ru",
    "dropbox.com",
    "we.tl",
    "sendgb.com",
    "filemoon.in",
    "files.to",
}


def is_file_host(url: str) -> bool:
    """True when the URL's host is a known premium file hoster.

    The dynamic registry (provider lists + admin ``custom_hosters``,
    ethos-nas#175) is consulted first; the frozen ``FILE_HOSTERS`` list stays as
    the offline baseline so routing keeps working without network or credentials.
    """
    try:
        host = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
    except Exception:  # noqa: BLE001 — malformed URL is simply "not a hoster"
        return False
    if not host:
        return False
    if download_hosters.host_is_known(host):
        return True
    return any(host == known or host.endswith("." + known) for known in FILE_HOSTERS)


#: Request headers a user may attach to a download task (ethos-nas#167).
#: Anything else (Host, Content-Length, custom auth schemes, …) is refused —
#: the engine must not be turned into a generic request forge.
TASK_HEADER_ALLOWLIST = ("Referer", "Cookie", "Authorization", "User-Agent")
_TASK_HEADER_MAX_VALUE = 4096
_TASK_HEADER_MAX_COUNT = 8


def sanitize_task_headers(headers) -> dict:
    """Validate user-supplied request headers for a download task (#167).

    Returns a canonically-cased ``{Header-Name: value}`` dict containing only
    the :data:`TASK_HEADER_ALLOWLIST` keys. Raises ``ValueError`` with a
    user-facing message on unknown keys, non-string values, CR/LF characters
    (header injection), oversized values or too many entries. Pure — no I/O.
    """
    if headers in (None, {}):
        return {}
    if not isinstance(headers, dict):
        raise ValueError("headers must be an object of name → value")
    if len(headers) > _TASK_HEADER_MAX_COUNT:
        raise ValueError(f"At most {_TASK_HEADER_MAX_COUNT} request headers are allowed")
    canonical = {name.lower(): name for name in TASK_HEADER_ALLOWLIST}
    out: dict[str, str] = {}
    for key, value in headers.items():
        canon = canonical.get(str(key).lower())
        if canon is None:
            raise ValueError(
                f"Unsupported request header {str(key)[:64]!r} — allowed: {', '.join(TASK_HEADER_ALLOWLIST)}"
            )
        if not isinstance(value, str):
            raise ValueError(f"Header {canon} must be a string")
        if len(value) > _TASK_HEADER_MAX_VALUE:
            raise ValueError(f"Header {canon} is too long (max {_TASK_HEADER_MAX_VALUE} characters)")
        if "\r" in value or "\n" in value:
            raise ValueError(f"Header {canon} must not contain line breaks")
        out[canon] = value
    return out


def parse_content_disposition(value: str) -> str:
    """Filename from a ``Content-Disposition`` header (RFC 6266 + RFC 5987).

    Prefers the extended form ``filename*=charset'lang'value`` with the
    percent-encoded value decoded through its declared charset, and falls back
    to a plain (optionally quoted) ``filename=``. Path components are stripped
    so a header can never steer a write outside the destination directory.
    Returns ``""`` when neither form yields a usable name. Pure — no I/O.
    """
    if not value:
        return ""
    # RFC 5987 extensibility grammar: charset ' language' value
    match = re.search(r"""filename\*\s*=\s*([^';"]*)'[^']*'((?:[^";]|\\.)+?)(?:\s*;|$)""", value, flags=re.IGNORECASE)
    if match:
        charset = (match.group(1) or "utf-8").strip() or "utf-8"
        try:
            name = urllib.parse.unquote_to_bytes(match.group(2).strip()).decode(charset, errors="replace")
        except LookupError:
            name = ""  # unknown charset — fall through to the plain filename
        name = os.path.basename(name.replace("\\", "/")).strip()
        if name:
            return name
    match = re.search(r"""filename\s*=\s*"?([^";]+)"?""", value, flags=re.IGNORECASE)
    if match:
        return os.path.basename(match.group(1).strip().replace("\\", "/")).strip()
    return ""


def parse_probe_headers(url: str, headers) -> dict:
    """Pure parser for a probed response → ``{size, name, content_type}``.

    No I/O (ethos-nas#176): the caller passes the final URL (after redirects)
    and the response headers — an ``http.client.HTTPMessage`` or any mapping.
    ``size`` is the Content-Length in bytes (``None`` when absent/invalid),
    ``name`` prefers the Content-Disposition filename and falls back to the
    URL path, ``content_type`` is the lowercased base MIME type (``""`` when
    absent).
    """

    def _header(name: str) -> str:
        value = None
        try:
            value = headers.get(name)
        except AttributeError:
            value = None
        if value is None and hasattr(headers, "items"):
            for key, val in headers.items():
                if str(key).lower() == name.lower():
                    value = val
                    break
        return str(value).strip() if value else ""

    size = None
    raw_size = _header("Content-Length")
    if raw_size.isdigit():
        size = int(raw_size)

    content_type = _header("Content-Type").split(";")[0].strip().lower()

    # RFC 6266/5987 parsing lives in parse_content_disposition so the probe
    # and the transfer engine agree on `filename=` vs `filename*=` (#167).
    name = parse_content_disposition(_header("Content-Disposition"))
    if not name:
        name = name_from_url(url)
    return {"size": size, "name": name, "content_type": content_type}


def name_from_url(url: str) -> str:
    """Default file name from a URL path (never empty)."""
    try:
        path = urllib.parse.urlparse(url).path
    except Exception:  # noqa: BLE001 — fall back to the raw string
        path = url
    base = os.path.basename(path.split("?")[0].split("#")[0]).strip()
    return base if base and base != "/" else "download.bin"


def validate_url(url: str, allowed_schemes: set[str] | None = None) -> str:
    """Return the trimmed URL or raise ``ValueError`` with a user-facing message."""
    text = (url or "").strip()
    if not text:
        raise ValueError("URL is required")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in (allowed_schemes or ALLOWED_SCHEMES):
        raise ValueError("Only http://, https://, ftp:// and ftps:// URLs are allowed")
    if not parsed.netloc:
        raise ValueError("URL must include a host")
    if parsed.scheme.lower() in ("ftp", "ftps") and (parsed.username or parsed.password):
        # Embedded credentials would land in the task list/store; the engine
        # only speaks anonymous FTP.
        raise ValueError("FTP URLs with embedded credentials are not supported — use anonymous access")
    return text


def is_blocked_ip(raw: str) -> bool:
    """True for loopback/private/link-local/reserved/multicast/unspecified IPs."""
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def safe_join(base: str, *parts: str) -> str:
    """Join provider-supplied relative paths under `base`, rejecting escapes.

    Torrent metadata (`info.files[].path`) and provider file lists are
    attacker-controlled. ``os.path.join(base, "../../etc/cron.d/x")`` must never
    leave the task's content directory; symlinks are checked too.

    Raises ``ValueError`` on an escape.
    """
    base_abs = os.path.abspath(base)
    dest = os.path.abspath(os.path.join(base_abs, *parts))
    if dest != base_abs and not dest.startswith(base_abs + os.sep):
        raise ValueError("unsafe path in torrent metadata")
    real_base = os.path.realpath(base_abs)
    real_parent = os.path.realpath(os.path.dirname(dest))
    if real_parent != real_base and not real_parent.startswith(real_base + os.sep):
        raise ValueError("unsafe path in torrent metadata (symlink escape)")
    return dest


def unique_dest(download_dir: str, name: str) -> str:
    """Destination that does not overwrite an existing file ("name (1).ext")."""
    target = os.path.join(download_dir, name)
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(name)
    counter = 1
    while os.path.exists(os.path.join(download_dir, f"{stem} ({counter}){ext}")):
        counter += 1
    return os.path.join(download_dir, f"{stem} ({counter}){ext}")
