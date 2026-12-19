"""Dynamic hoster registry for the Downloads engine (ethos-nas#175).

The frozen ``FILE_HOSTERS`` / ``KNOWN_HOSTERS`` lists baked into the code are a
snapshot that drifts from what the debrid providers actually support: a new
hoster either lands as an HTML landing page in the direct engine or is wrongly
refused. The providers keep current lists of their own — AllDebrid publishes
them through ``GET /v4/hosts/domains`` and tb7.pl through ``/jdhostingi.txt``
(already scraped by :func:`backend.services.tb7.hosters`).

This module merges that live knowledge with the admin-configured
``custom_hosters`` (download config) and caches the result in ``json_store``
with a TTL. Two rules keep it safe:

- **Routing reads the cache only** (:func:`cached_domains` / :func:`host_is_known`
  never touch the network), so a download decision can never block on — or be
  flaked by — a provider API. Callers fall back to their frozen lists whenever
  the cache is empty or stale.
- **``refresh()`` is the single network function** and is triggered explicitly
  from the router layer (provider verify / catalogue), gated per provider:
  AllDebrid is fetched only with an API key, tb7 only when configured. Any
  failure keeps the previous lists and shortens the TTL so a transient outage
  retries soon instead of pinning stale data.
"""

import logging
import threading
import time

from backend.config import settings
from backend.services import debrid, json_store, tb7

logger = logging.getLogger("ethos-nas.services.download_hosters")

#: Persistent cache — json_store gives atomic writes and quarantine-on-corruption.
_STORE = json_store.get(settings.DATA_DIR / "download_hosters.json", dict, version=1)

#: A successful fetch stays valid for this long; after a failed fetch the
#: registry retries sooner so one outage does not pin stale data for hours.
CACHE_TTL = 6 * 3600
RETRY_TTL = 300

#: Upper bound per provider list — real registries are a few hundred domains.
MAX_HOSTERS = 2000

_lock = threading.Lock()


def _clean_hosts(raw) -> list:
    """Lowercase, validate, de-duplicate and bound one provider's domain list."""
    out: list = []
    seen: set = set()
    for item in raw if isinstance(raw, (list, tuple)) else []:
        host = str(item or "").strip().lower().lstrip(".")
        # Minimal domain sanity: alphanumerics/dots/dashes with a dot inside —
        # no scheme, path, space or wildcard can sneak into the registry.
        if not host or "." not in host or not all(c.isalnum() or c in ".-" for c in host):
            continue
        if host in seen:
            continue
        seen.add(host)
        out.append(host)
        if len(out) >= MAX_HOSTERS:
            break
    return out


def _global_debrid() -> dict:
    """The global ``debrid`` config block ({} when unreadable).

    Lazy import: ``download_config`` imports ``download_providers``, which
    imports this module — a top-level import here would close the cycle.
    """
    try:
        from backend.services import download_config

        data = download_config.global_config()
    except Exception:  # noqa: BLE001 — a config hiccup must not break routing
        logger.error("Could not read the download config for the hoster registry", exc_info=True)
        return {}
    db = data.get("debrid") if isinstance(data, dict) else None
    return db if isinstance(db, dict) else {}


def _alldebrid_key() -> str:
    return str(_global_debrid().get("alldebrid_api_key") or "").strip()


def _tb7_configured() -> bool:
    return bool(str(_global_debrid().get("tb7_username") or "").strip())


def custom_hosters() -> list:
    """Admin-configured extra hoster domains (download config ``custom_hosters``)."""
    try:
        from backend.services import download_config

        return download_config.custom_hosters()
    except Exception:  # noqa: BLE001 — routing falls back to the frozen lists
        logger.error("Could not read custom_hosters from the download config", exc_info=True)
        return []


def refresh(force: bool = False) -> dict:
    """Fetch the configured providers' hoster lists and cache them. Never raises.

    Returns the cache entry ``{at, ttl, alldebrid, tb7}``. Each provider is only
    fetched when it is actually configured (AllDebrid needs an API key, tb7 a
    username); on failure the previous list is kept and the entry gets the short
    ``RETRY_TTL`` so routing keeps working from the frozen fallback meanwhile.
    """
    now = time.time()
    with _lock:
        data = _STORE.load()
        if not isinstance(data, dict):
            data = {}
        try:
            cached_at = float(data.get("at") or 0)
            ttl = float(data.get("ttl") or CACHE_TTL)
        except (TypeError, ValueError):
            cached_at, ttl = 0.0, 0.0
        if not force and cached_at and (now - cached_at) < ttl:
            return data

        entry = {
            "at": now,
            "ttl": CACHE_TTL,
            "alldebrid": _clean_hosts(data.get("alldebrid")),
            "tb7": _clean_hosts(data.get("tb7")),
        }
        failed = False

        key = _alldebrid_key()
        if key:
            try:
                hosts = debrid.ad_hosts(key)
                if hosts:
                    entry["alldebrid"] = _clean_hosts(hosts)
                else:
                    failed = True
            except Exception as exc:  # noqa: BLE001 — keep the cached list
                logger.warning("AllDebrid hoster list unavailable (%s) — keeping the cached one", exc)
                failed = True

        if _tb7_configured():
            try:
                hosts = tb7.hosters()  # own in-memory cache + built-in fallback list
                if hosts:
                    entry["tb7"] = _clean_hosts(hosts)
                else:
                    failed = True
            except Exception as exc:  # noqa: BLE001 — keep the cached list
                logger.warning("tb7.pl hoster list unavailable (%s) — keeping the cached one", exc)
                failed = True

        if failed:
            entry["ttl"] = RETRY_TTL
        try:
            _STORE.save(entry)
        except Exception:  # noqa: BLE001 — a cache write failure is not fatal
            logger.error("Could not persist the hoster registry cache", exc_info=True)
        return entry


def cached_domains() -> set:
    """Every domain the registry currently knows: provider cache + custom.

    Cache-only — never fetches. Routing uses this so a download decision never
    blocks on the network; an empty or stale cache simply means the callers'
    frozen lists (their fallback) decide.
    """
    data = _STORE.load()
    if not isinstance(data, dict):
        data = {}
    domains = set(_clean_hosts(data.get("alldebrid")))
    domains.update(_clean_hosts(data.get("tb7")))
    domains.update(custom_hosters())
    return domains


def host_is_known(host: str) -> bool:
    """True when `host` is (or is a subdomain of) a registered hoster domain."""
    host = (host or "").strip().lower()
    if not host:
        return False
    for known in cached_domains():
        if host == known or host.endswith("." + known):
            return True
    return False
