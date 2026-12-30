"""Provider registry for the Downloads engine.

One place that describes every download provider the engine can use:

- **torrent providers** (Real-Debrid, AllDebrid, TorBox) cache a magnet and
  expose direct file links;
- **link providers** (AllDebrid, tb7.pl) turn a premium file-hoster URL into a
  direct link.

The router, config masking, `/api/downloads/verify`, `/api/downloads/providers`
and the package UI all read this registry instead of carrying hardcoded
provider/key lists. Adding a provider means adding one `ProviderSpec` here (and
a client module when it speaks its own protocol).

A provider with `kind="engine"` runs inside a loopback package (today:
`local` → `ethos-torrent-engine`, client `download_torrent_client.py`) and
declares **no credentials** — `credentials_complete()` treats a credential-less
engine provider as always complete.

Providers are configured in two independent slots (`debrid.provider` for
torrents, `debrid.link_provider` for hoster links), so a torrent debrid and a
multihoster can be active at the same time.

The existing Real-Debrid / AllDebrid / TorBox clients live in
`backend/services/debrid.py`; tb7.pl lives in `backend/services/tb7.py`.
"""

import dataclasses
import logging
import urllib.parse

from backend.services import debrid, download_hosters, download_urls, tb7

logger = logging.getLogger("ethos-nas.services.download_providers")

CAP_TORRENTS = "torrents"
CAP_LINK_UNLOCK = "link_unlock"
CAP_NZB_SEARCH = "nzb_search"

HOSTER_MATCH_NONE = "none"
HOSTER_MATCH_ANY = "any"
HOSTER_MATCH_LIST = "list"

SLOT_TORRENT = "torrent"
SLOT_LINK = "link"


@dataclasses.dataclass(frozen=True)
class CredentialField:
    """One credential input (stored under `debrid.<name>` in the config)."""

    name: str
    label: str
    secret: bool = True
    kind: str = "text"  # "text" | "password"
    placeholder: str = ""


@dataclasses.dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    kind: str  # "debrid" | "multihoster" | "engine"
    homepage: str
    credentials: tuple
    capabilities: frozenset
    hoster_match: str = HOSTER_MATCH_NONE
    description: str = ""


_AD_KEY = CredentialField("alldebrid_api_key", "API key", secret=True, kind="password")

_PROVIDERS = (
    ProviderSpec(
        id="realdebrid",
        label="Real-Debrid",
        kind="debrid",
        homepage="https://real-debrid.com",
        credentials=(CredentialField("realdebrid_api_token", "API token", secret=True, kind="password"),),
        capabilities=frozenset({CAP_TORRENTS}),
        description="Torrents and magnets; cached files are streamed to the NAS.",
    ),
    ProviderSpec(
        id="alldebrid",
        label="AllDebrid",
        kind="debrid",
        homepage="https://alldebrid.com",
        credentials=(_AD_KEY,),
        capabilities=frozenset({CAP_TORRENTS, CAP_LINK_UNLOCK}),
        hoster_match=HOSTER_MATCH_ANY,
        description="Torrents, magnets and premium hoster links.",
    ),
    ProviderSpec(
        id="torbox",
        label="TorBox",
        kind="debrid",
        homepage="https://torbox.app",
        credentials=(CredentialField("torbox_api_key", "API key", secret=True, kind="password"),),
        capabilities=frozenset({CAP_TORRENTS}),
        description="Torrents and magnets (all files are downloaded).",
    ),
    ProviderSpec(
        id="local",
        label="Local torrent engine",
        kind="engine",
        homepage="",
        credentials=(),
        capabilities=frozenset({CAP_TORRENTS}),
        description=(
            "Downloads torrents and magnets locally through the Torrent Engine "
            "package (aria2c) — no debrid account needed."
        ),
    ),
    ProviderSpec(
        id="tb7",
        label="tb7.pl",
        kind="multihoster",
        homepage="https://tb7.pl",
        credentials=(
            CredentialField("tb7_username", "Username", secret=False, kind="text"),
            CredentialField("tb7_password", "Password", secret=True, kind="password"),
        ),
        capabilities=frozenset({CAP_LINK_UNLOCK}),
        hoster_match=HOSTER_MATCH_LIST,
        description="Polish multihoster: premium links for the hosters it lists (10 GB/24 h).",
    ),
    ProviderSpec(
        id="nzbgeek",
        label="NZBGeek",
        kind="nzb_indexer",
        homepage="https://nzbgeek.com",
        credentials=(
            CredentialField("nzbgeek_api_key", "API key", secret=True, kind="password"),
            CredentialField("nzbgeek_rate_limit", "Rate limit (req/min)", secret=False, kind="text", placeholder="60"),
        ),
        capabilities=frozenset({CAP_NZB_SEARCH}),
        description="Usenet indexer search for NZB files.",
    ),
    ProviderSpec(
        id="dognzb",
        label="DogNZB",
        kind="nzb_indexer",
        homepage="https://dognzb.com",
        credentials=(
            CredentialField("dognzb_api_key", "API key", secret=True, kind="password"),
            CredentialField("dognzb_rate_limit", "Rate limit (req/min)", secret=False, kind="text", placeholder="60"),
        ),
        capabilities=frozenset({CAP_NZB_SEARCH}),
        description="Usenet indexer search for NZB files.",
    ),
    ProviderSpec(
        id="usenet_crawler",
        label="Usenet Crawler",
        kind="nzb_indexer",
        homepage="",
        credentials=(
            CredentialField("usenet_crawler_api_key", "API key", secret=True, kind="password"),
            CredentialField("usenet_crawler_rate_limit", "Rate limit (req/min)", secret=False, kind="text", placeholder="30"),
        ),
        capabilities=frozenset({CAP_NZB_SEARCH}),
        description="Custom Usenet crawler indexer.",
    ),
    ProviderSpec(
        id="nzb_custom",
        label="Custom NZB Indexer",
        kind="nzb_indexer",
        homepage="",
        credentials=(
            CredentialField("nzb_custom_api_key", "API key", secret=True, kind="password"),
            CredentialField("nzb_custom_base_url", "Base URL", secret=False, kind="text", placeholder="https://"),
            CredentialField("nzb_custom_rate_limit", "Rate limit (req/min)", secret=False, kind="text", placeholder="60"),
        ),
        capabilities=frozenset({CAP_NZB_SEARCH}),
        description="Custom NZB indexer with own API endpoint.",
    ),
)

PROVIDERS = {spec.id: spec for spec in _PROVIDERS}


# ── Metadata ─────────────────────────────────────────────────────────────────


def all_specs() -> tuple:
    """Every provider in display order."""
    return _PROVIDERS


def get(provider: str):
    """ProviderSpec or None."""
    return PROVIDERS.get(str(provider or "").strip())


def provider_label(provider: str) -> str:
    """Human label for `provider` (the raw id when unknown)."""
    spec = get(provider)
    return spec.label if spec else str(provider)


def provider_ids() -> tuple:
    return tuple(spec.id for spec in _PROVIDERS)


def ids_by_capability(capability: str) -> tuple:
    return tuple(spec.id for spec in _PROVIDERS if capability in spec.capabilities)


def supports(provider: str, capability: str) -> bool:
    spec = get(provider)
    return bool(spec and capability in spec.capabilities)


def is_torrent_provider(provider: str) -> bool:
    return supports(provider, CAP_TORRENTS)


def is_link_provider(provider: str) -> bool:
    return supports(provider, CAP_LINK_UNLOCK)


def eligible_slots(provider: str) -> list:
    slots = []
    if is_torrent_provider(provider):
        slots.append(SLOT_TORRENT)
    if is_link_provider(provider):
        slots.append(SLOT_LINK)
    return slots


def credential_fields(provider: str) -> tuple:
    spec = get(provider)
    return spec.credentials if spec else ()


# ── Credentials ──────────────────────────────────────────────────────────────


def provider_credentials(cfg: dict, provider: str) -> dict:
    """Credential values for `provider` from the downloads config."""
    spec = get(provider)
    db = (cfg or {}).get("debrid") or {}
    if not spec or not isinstance(db, dict):
        return {}
    return {f.name: str(db.get(f.name) or "").strip() for f in spec.credentials}


def credentials_complete(provider: str, creds: dict) -> bool:
    """True when every declared credential field has a value.

    A credential-less `kind="engine"` provider (e.g. `local`) is always
    complete — it authenticates nothing; its package availability is checked
    by the caller instead.
    """
    spec = get(provider)
    fields = credential_fields(provider)
    if not fields:
        return bool(spec and spec.kind == "engine")
    return all(str((creds or {}).get(f.name) or "").strip() for f in fields)


def needs_secret(provider: str) -> bool:
    """True when the provider declares at least one secret credential field."""
    return any(field.secret for field in credential_fields(provider))


def primary_secret(provider: str, creds: dict) -> str:
    """First secret credential (the legacy single-key providers' key)."""
    for field in credential_fields(provider):
        if field.secret:
            return str((creds or {}).get(field.name) or "").strip()
    return ""


def credentials_from_secret(provider: str, secret: str) -> dict:
    """Build a credentials dict from one secret (legacy `_debrid_key` tasks).

    Only works for providers with exactly one credential field; a multihoster
    that also needs a username has to be re-read from the config.
    """
    fields = credential_fields(provider)
    if len(fields) == 1 and fields[0].secret:
        return {fields[0].name: str(secret or "").strip()}
    return {}


def mask_credentials(db: dict) -> dict:
    """Copy of the `debrid` config block with every secret value masked."""
    out = dict(db) if isinstance(db, dict) else {}
    for spec in _PROVIDERS:
        for field in spec.credentials:
            if not field.secret:
                continue
            value = out.get(field.name)
            if isinstance(value, str) and value:
                out[field.name] = ("****" + value[-4:]) if len(value) > 6 else "****"
    return out


def merge_credential_values(current: dict, incoming: dict) -> dict:
    """Merge a config POST into the stored block, keeping masked/absent secrets."""
    out = dict(current) if isinstance(current, dict) else {}
    for spec in _PROVIDERS:
        for field in spec.credentials:
            if field.name not in (incoming or {}):
                continue
            value = incoming.get(field.name)
            if not isinstance(value, str):
                continue
            value = value.strip()
            if field.secret and "****" in value:
                continue
            out[field.name] = value
    return out


# ── Slot resolution ──────────────────────────────────────────────────────────


def torrent_provider(cfg: dict) -> tuple:
    """(provider_id, credentials) for the torrent slot; ("", {}) when unset."""
    name = str(((cfg or {}).get("debrid") or {}).get("provider") or "").strip()
    if not is_torrent_provider(name):
        return "", {}
    return name, provider_credentials(cfg, name)


def link_provider(cfg: dict) -> tuple:
    """(provider_id, credentials) for the hoster-link slot; ("", {}) when unset."""
    name = str(((cfg or {}).get("debrid") or {}).get("link_provider") or "").strip()
    if not is_link_provider(name):
        return "", {}
    return name, provider_credentials(cfg, name)


# Premium file hosters serve an HTML landing page, not the file itself: such a
# link can only be downloaded through a link provider. Used to refuse routing
# them to the plain HTTP engine (which would save the web page).
KNOWN_HOSTERS = (
    "rapidgator.net",
    "nitroflare.com",
    "turbobit.net",
    "hitfile.net",
    "katfile.com",
    "1fichier.com",
    "ddownload.com",
    "filefactory.com",
    "uploadgig.com",
    "k2s.cc",
    "keep2share.cc",
    "filejoker.net",
    "mega.nz",
)


# ── Hoster routing ───────────────────────────────────────────────────────────


def _url_host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def host_matches(provider: str, url: str) -> bool:
    """True when `provider` can unlock links from this URL's host."""
    spec = get(provider)
    if not spec or CAP_LINK_UNLOCK not in spec.capabilities:
        return False
    host = _url_host(url)
    if not host:
        return False
    if spec.hoster_match == HOSTER_MATCH_ANY:
        return True
    if spec.hoster_match != HOSTER_MATCH_LIST:
        return False
    for known in hosters(provider):
        if host == known or host.endswith("." + known):
            return True
    return False


def hosters(provider: str) -> list:
    """Hoster domains a provider supports ([] when it accepts any host)."""
    if provider == "tb7":
        return tb7.hosters()
    return []


def is_known_hoster(url: str) -> bool:
    """True for a premium file-host landing page (never a direct file URL).

    The dynamic registry (provider lists + admin ``custom_hosters``,
    ethos-nas#175) is consulted first; the frozen ``KNOWN_HOSTERS`` list stays as
    the offline fallback.
    """
    host = _url_host(url)
    if not host:
        return False
    if download_hosters.host_is_known(host):
        return True
    return any(host == known or host.endswith("." + known) for known in KNOWN_HOSTERS)


def is_premium_hoster(url: str) -> bool:
    """True for any known premium file hoster (dynamic registry + static lists).

    Single decision point for "is this a premium hoster link" — the dynamic
    registry (ethos-nas#175: provider lists + admin ``custom_hosters``) merged
    with the freezed ``KNOWN_HOSTERS``/``FILE_HOSTERS`` offline fallback. The
    downloads probe endpoint (#176) uses this for its ``hoster`` flag.
    """
    return is_known_hoster(url) or download_urls.is_file_host(url)


def configured_link_providers(cfg: dict) -> list:
    """Every link provider with complete credentials, primary slot first."""
    preferred = str(((cfg or {}).get("debrid") or {}).get("link_provider") or "").strip()
    found = []
    for spec in _PROVIDERS:
        if CAP_LINK_UNLOCK not in spec.capabilities:
            continue
        creds = provider_credentials(cfg, spec.id)
        if credentials_complete(spec.id, creds):
            found.append((spec.id, creds))
    # Stable sort: the configured slot stays first, the rest keep registry order.
    found.sort(key=lambda pair: 0 if pair[0] == preferred else 1)
    return found


def _looks_like_hoster_page(cfg: dict, url: str) -> bool:
    """True when `url` is (or looks like) a premium file-host landing page.

    Static lists first; a configured multihoster's own hoster list also counts,
    so an "any host" provider can still act as the fallback for hosts only that
    multihoster knows about (#174).
    """
    if is_known_hoster(url) or download_urls.is_file_host(url):
        return True
    for pid, _creds in configured_link_providers(cfg):
        spec = get(pid)
        if spec is not None and spec.hoster_match == HOSTER_MATCH_LIST and host_matches(pid, url):
            return True
    return False


def link_candidates(cfg: dict, url: str) -> list:
    """Configured link providers that can unlock `url`, primary slot first.

    Every configured provider is a candidate, not only the one in
    `debrid.link_provider`: a second account (AllDebrid unlocks any host) takes
    over when the primary one does not list the hoster or its unlock fails.

    An "any host" provider only counts for URLs that actually look like premium
    file-host pages — a plain direct link (e.g. a .dmg from a software mirror)
    must go to the built-in HTTP engine instead, or every download would die at
    the provider with "host not supported" (#174). Pinning `source=<provider>`
    bypasses this check.
    """
    generic = _looks_like_hoster_page(cfg, url)
    out = []
    for pid, creds in configured_link_providers(cfg):
        spec = get(pid)
        if spec is not None and spec.hoster_match == HOSTER_MATCH_ANY and not generic:
            continue
        if host_matches(pid, url):
            out.append((pid, creds))
    return out


# ── Streaming engine routing (#170) ──────────────────────────────────────────
# Streaming URLs (HLS/DASH playlists, yt-dlp-supported sites) cannot be carried
# by the built-in HTTP engine — they are routed to the `ethos-download-engine`
# package over loopback (contract: docs/download-sources.md §Phase 6). The
# decision is pure here; the router checks package availability and maps
# EngineMissing/EngineError to HTTP responses.

ENGINE_SOURCE_PREFIX = "engine:"
STREAM_ENGINES = ("ethos-download-engine",)
DEFAULT_STREAM_ENGINE = STREAM_ENGINES[0]

# Playlist/container extensions that are never a plain file download.
STREAM_EXTENSIONS = (".m3u8", ".mpd")

# Known streaming services yt-dlp extracts (host suffix match).
STREAMING_HOSTS = (
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "twitch.tv",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "facebook.com",
    "dailymail.co.uk",
    "reuters.com",
    "bitchute.com",
)


def is_streaming_url(url: str) -> bool:
    """True for HLS/DASH playlist URLs and known streaming-service pages."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    path = (parsed.path or "").lower()
    if path.endswith(STREAM_EXTENSIONS):
        return True
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == known or host.endswith("." + known) for known in STREAMING_HOSTS)


# ── Per-task source selection ────────────────────────────────────────────────
class SourceError(ValueError):
    """Invalid or contradictory per-task `source` (the router maps it to HTTP 400)."""


def parse_source(raw) -> str:
    """Normalize a requested `source`: "auto" | "direct" | <provider id> | engine:<id>."""
    text = str(raw or "").strip().lower()
    if text in ("", "auto"):
        return "auto"
    if text == "direct":
        return "direct"
    if text in PROVIDERS:
        return text
    if text.startswith(ENGINE_SOURCE_PREFIX):
        engine_id = text[len(ENGINE_SOURCE_PREFIX) :]
        if engine_id not in STREAM_ENGINES:
            valid_engines = ", ".join(STREAM_ENGINES)
            raise SourceError(f"Unknown streaming engine {str(raw)!r} — available engines: {valid_engines}")
        return text
    valid = ", ".join(("auto", "direct", *provider_ids(), f"{ENGINE_SOURCE_PREFIX}<id>"))
    raise SourceError(f"Unknown download source {str(raw)!r} — use one of: {valid}")


def select_engine_route(cfg: dict, url: str, source="auto") -> tuple:
    """Decide whether a URL goes to the streaming engine package (#170).

    Returns ``(use_engine, engine_id)``. Pure decision from `source` + URL
    shape — the router checks package availability afterwards: an explicit
    ``engine:<id>`` always routes to the engine (missing package → 503), while
    ``auto`` only routes streaming URLs when the engine is installed (otherwise
    it keeps the legacy direct/hoster routing).
    """
    mode = parse_source(source)
    if mode.startswith(ENGINE_SOURCE_PREFIX):
        return True, mode[len(ENGINE_SOURCE_PREFIX) :]
    if mode == "auto" and is_streaming_url(url):
        return True, DEFAULT_STREAM_ENGINE
    return False, ""


def select_link_route(cfg: dict, url: str, source="auto") -> tuple:
    """Decide how a non-magnet URL is downloaded.

    Returns ``(mode, provider_id, credentials)`` where ``mode`` is ``"direct"``
    (the built-in HTTP engine) or ``"hoster"`` (unlock through ``provider_id``).
    ``source="auto"`` keeps the legacy routing; ``"direct"`` forces the HTTP
    engine even for a known file hoster; a provider id pins that provider and
    requires it to be a configured link provider that supports the host.
    """
    mode = parse_source(source)
    if mode == "direct":
        return "direct", "", {}
    if mode != "auto":
        label = provider_label(mode)
        if not is_link_provider(mode):
            raise SourceError(f"{label} does not unlock hoster links — pick a link provider or 'direct'")
        creds = provider_credentials(cfg, mode)
        if not credentials_complete(mode, creds):
            raise SourceError(f"{label} is not configured — add its credentials in Settings → Providers")
        if not host_matches(mode, url):
            raise SourceError(f"{label} does not support {(_url_host(url) or 'this host')}")
        return "hoster", mode, creds
    candidates = link_candidates(cfg, url)
    if candidates:
        pid, creds = candidates[0]
        return "hoster", pid, creds
    if is_known_hoster(url):
        configured = configured_link_providers(cfg)
        names = ", ".join(provider_label(pid) for pid, _creds in configured) or "none"
        host = _url_host(url) or "this host"
        raise SourceError(
            f"{host} is a premium file hoster — this link needs a link provider. "
            f"Configured: {names}. Add one that supports this host in "
            "Settings → Providers (AllDebrid unlocks any host)."
        )
    return "direct", "", {}


def select_torrent_provider(cfg: dict, source="auto") -> tuple:
    """(provider_id, credentials) for a magnet/.torrent task under `source`."""
    mode = parse_source(source)
    if mode == "direct":
        raise SourceError("Magnet and .torrent downloads need a torrent provider — 'direct' only handles URLs")
    if mode != "auto":
        label = provider_label(mode)
        if not is_torrent_provider(mode):
            raise SourceError(f"{label} does not handle torrents or magnets")
        creds = provider_credentials(cfg, mode)
        if not credentials_complete(mode, creds):
            raise SourceError(f"{label} is not configured — add its credentials in Settings → Providers")
        return mode, creds
    provider, creds = torrent_provider(cfg)
    if not provider or (needs_secret(provider) and not primary_secret(provider, creds)):
        raise SourceError(
            "No torrent/debrid provider configured — set one in Settings (tb7.pl only handles hoster links)"
        )
    return provider, creds


# ── Dispatch ─────────────────────────────────────────────────────────────────


def resolve_link(provider: str, creds: dict, url: str, stop=None) -> dict:
    """Resolve a premium hoster URL into a direct link.

    Returns `{url, name, size, headers}`; `headers` is optional request metadata
    (Referer/Cookie) that must be sent with the download, and only for hosts
    that actually need it.
    """
    if provider == "alldebrid":
        key = str((creds or {}).get("alldebrid_api_key") or "").strip()
        info = debrid.ad_link_info(key, url)
        link = debrid.ad_unlock(key, url, stop)
        return {
            "url": str(link.get("url") or ""),
            "name": str(link.get("name") or info.get("name") or ""),
            "size": int(link.get("size") or info.get("size") or 0),
            "headers": {},
        }
    if provider == "tb7":
        return tb7.resolve_link(creds, url, stop)
    raise RuntimeError(f"Provider {provider!r} does not support hoster links")


def verify(provider: str, creds: dict) -> dict:
    """Probe credentials. Returns `{ok, account?}`.

    Provider-side rejections raise `ProviderHTTPError(401, …)` so the router can
    keep mapping them to HTTP 401; network/API failures propagate as 502.
    """
    spec = get(provider)
    if not spec:
        return {"ok": False}
    if provider == "tb7":
        return tb7.verify(creds)
    if spec.kind == "engine":
        # Engine providers authenticate nothing — "verify" probes the package.
        from backend.services import download_torrent_client as _torrent_engine

        return {"ok": _torrent_engine.is_installed()}
    ok = debrid.verify(provider, primary_secret(provider, creds))
    return {"ok": bool(ok)}


def account_info(provider: str, creds: dict) -> dict:
    """Live account summary for debrid providers (tb7.pl and Real/All/TorBox)."""
    if provider == "tb7":
        return tb7.account_info(creds)
    key = primary_secret(provider, creds)
    if not key:
        return {}
    try:
        return debrid.account_info(provider, key)
    except Exception:
        # Non-fatal: account info is best-effort, do not break the provider catalogue
        logger.warning("Could not fetch account info for %s", provider, exc_info=True)
        return {}


def cached_account(provider: str, creds: dict) -> dict:
    """Last known account summary without a network call."""
    if provider == "tb7":
        return tb7.cached_account(creds)
    return {}
