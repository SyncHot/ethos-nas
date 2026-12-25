"""Podcast RSS/Atom feed parsing (TODO.md P2-04).

The previous parser was a hand-rolled regex port of the Android client: it split
`<item>` blocks with a `.*?` regex (breaks on a CDATA body that contains a
closing item tag), could not follow nested `<image><url>` reliably, and mattered for
anything a real podcast host emits. This uses `xml.etree.ElementTree` and works
on *local* tag names, so `itunes:`, `podcast:` and any other namespace prefix
behave the same.

Two feed dialects are handled:

  RSS 2.0   <rss><channel><item>…   pubDate, enclosure url, guid, itunes:duration
  Atom      <feed><entry>…          published/updated, link rel="enclosure"

Output (unchanged from the router version, so both clients keep working):

  {"title", "description", "cover_url",
   "episodes": [{"id", "title", "artist", "thumb", "dur", "file_url", "date"}]}

Any feed the parser cannot understand raises `FeedError`; the router turns that
into a 422 with the same message the UI already shows. Episodes without an audio
URL are dropped (they cannot be played) and a feed with no playable episode is an
error, not an empty list.

The fetch/cache half of the ``/podcast-feed`` proxy lives here too (P2-04):
browsers would hit CORS on third-party feeds, so the web client asks the NAS to
fetch + parse instead. The SSRF validation stays in the router (the caller
validates before handing the URL to ``feed_response``).
"""

import asyncio
import hashlib
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from fastapi import HTTPException

from backend.services.music_catalogs import proxy_artwork

logger = logging.getLogger("ethos-nas.services.podcast_service")

MAX_EPISODES = 50


class FeedError(Exception):
    """The document is not a usable RSS/Atom feed (message is user-facing)."""


def _local(tag: str) -> str:
    """`{http://www.itunes.com/…}duration` → `duration`."""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _text(el: ET.Element | None) -> str:
    """All text inside an element (CDATA and nested markup included)."""
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def _child(el: ET.Element | None, name: str) -> ET.Element | None:
    if el is None:
        return None
    for child in el:
        if _local(child.tag) == name:
            return child
    return None


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in el if _local(child.tag) == name]


def _attr(el: ET.Element | None, *names: str) -> str:
    """First matching attribute by local name (`href`, `url`, …)."""
    if el is None:
        return ""
    for key, value in el.attrib.items():
        if _local(key) in names and value:
            return value.strip()
    return ""


def clean_html(s: str) -> str:
    """Flatten an HTML description to plain text (single line, no tags)."""
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"</p\s*>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def parse_duration(s: str) -> int:
    """`3723`, `62:03` or `1:02:03` → seconds (0 when unparseable)."""
    t = (s or "").strip()
    if not t:
        return 0
    if t.isdigit():
        return int(t)
    parts = []
    for part in t.split(":"):
        if not part.strip().isdigit():
            return 0
        parts.append(int(part))
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return 0


def parse_rfc822(s: str) -> int:
    """RFC 822 / RFC 2822 date (RSS `pubDate`) → epoch seconds (0 on failure)."""
    if not (s or "").strip():
        return 0
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(s.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (TypeError, ValueError):
        return 0


def parse_iso8601(s: str) -> int:
    """ISO 8601 date (Atom `published`) → epoch seconds (0 on failure)."""
    if not (s or "").strip():
        return 0
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _cover_url(channel: ET.Element) -> str:
    """`<itunes:image href>` → `<image><url>` → `<logo>`/`<icon>`."""
    image = _child(channel, "image")
    for candidate in (_attr(image, "href", "url"), _attr(_child(channel, "image"), "href", "url")):
        if candidate:
            return candidate
    url = _text(_child(image, "url"))
    if url:
        return url
    return _text(_child(channel, "logo")) or _text(_child(channel, "icon"))


def _episode_media_url(item: ET.Element, is_atom: bool) -> str:
    """Audio URL: `enclosure url`, then Atom `link rel="enclosure" href`."""
    url = _attr(_child(item, "enclosure"), "url")
    if url:
        return url
    for link in _children(item, "link"):
        rel = _attr(link, "rel").lower()
        if rel == "enclosure":
            href = _attr(link, "href")
            if href:
                return href
    # Some hosts put the media URL in <media:content url="…">
    for child in item:
        if _local(child.tag) == "content":
            candidate = _attr(child, "url")
            if candidate:
                return candidate
    # RSS 2.0 without an enclosure: <link> is the episode page, not audio.
    return ""


def _episode_link(item: ET.Element, is_atom: bool) -> str:
    if is_atom:
        for link in _children(item, "link"):
            if _attr(link, "rel").lower() in ("", "alternate"):
                href = _attr(link, "href")
                if href:
                    return href
        return _text(_child(item, "id"))
    return _text(_child(item, "link")) or _text(_child(item, "guid"))


def _episode_date(item: ET.Element, is_atom: bool) -> int:
    rfc = parse_rfc822(_text(_child(item, "pubdate")))
    if rfc:
        return rfc
    for name in ("published", "updated", "date"):
        iso = parse_iso8601(_text(_child(item, name)))
        if iso:
            return iso
    return 0


def parse_feed(xml_text: str, max_episodes: int = MAX_EPISODES) -> dict:
    """Parse an RSS 2.0 or Atom document into the EthOS podcast shape.

    Raises `FeedError` when the document is not a feed or has no playable episode.
    """
    raw = (xml_text or "").strip()
    if not raw:
        raise FeedError("Pusty dokument — to nie jest feed RSS/Atom")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        logger.warning("Podcast feed is not valid XML: %s", exc)
        raise FeedError("To nie wygląda na feed RSS/Atom") from exc

    root_name = _local(root.tag)
    if root_name == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise FeedError("Feed RSS bez kanału")
        is_atom = False
    elif root_name == "feed":
        channel = root
        is_atom = True
    elif root_name == "rdf":  # RSS 1.0
        channel = _child(root, "channel") or root
        is_atom = False
    else:
        raise FeedError("To nie wygląda na feed RSS/Atom")

    title = _text(_child(channel, "title")) or _text(_child(channel, "itunes:title")) or "Podcast"
    description = clean_html(
        _text(_child(channel, "description")) or _text(_child(channel, "summary")) or _text(_child(channel, "subtitle"))
    )[:300]
    cover_url = _cover_url(channel)

    items = _children(channel, "entry" if is_atom else "item")
    if not items:
        # Be tolerant: some feeds omit <channel> wrapper or use the other dialect.
        items = [el for el in root.iter() if _local(el.tag) in ("item", "entry")]
        is_atom = bool(items) and _local(items[0].tag) == "entry"
    if not items:
        raise FeedError("Feed nie zawiera odcinków")

    episodes: list[dict] = []
    for item in items:
        media_url = _episode_media_url(item, is_atom)
        if not media_url:
            continue  # no audio file — the episode cannot be played
        ep_title = _text(_child(item, "title")) or "Odcinek"
        link = _episode_link(item, is_atom)
        ep_id = (
            _text(_child(item, "guid"))
            or _text(_child(item, "id"))
            or link
            or hashlib.sha256(ep_title.encode()).hexdigest()[:16]
        )
        chapters_el = _child(item, "chapters")
        chapters_url = ""
        if chapters_el is not None:
            chapters_url = (chapters_el.get("url") or chapters_el.get("href") or _text(chapters_el) or "").strip()
        episodes.append(
            {
                "id": ep_id,
                "title": ep_title,
                "chapters_url": chapters_url,
                "artist": title,
                "thumb": cover_url,
                "dur": parse_duration(_text(_child(item, "duration"))),
                "file_url": media_url,
                "date": _episode_date(item, is_atom),
            }
        )

    if not episodes:
        raise FeedError("Feed nie zawiera odcinków z plikiem audio")

    episodes.sort(key=lambda e: e["date"], reverse=True)
    return {
        "title": title,
        "description": description,
        "cover_url": cover_url,
        "episodes": episodes[: max(1, max_episodes)],
    }


# ── Feed proxy (fetch + in-memory cache) — P2-04, moved from routers/music.py ──

_feed_cache: dict[str, tuple[float, dict]] = {}
FEED_CACHE_TTL = 600  # s
FEED_CACHE_MAX = 128  # hard entry cap — keys are arbitrary user-supplied URLs (#493)


def _cache_put(url: str, now: float, result: dict) -> None:
    """Store a parsed feed while keeping ``_feed_cache`` bounded (#493).

    Expired entries are dropped opportunistically; if the cap is still
    exceeded afterwards the oldest entry (by timestamp) goes first. Without
    this, probing many distinct feed URLs grows the dict until restart.
    """
    for stale in [u for u, (ts, _) in _feed_cache.items() if now - ts >= FEED_CACHE_TTL]:
        del _feed_cache[stale]
    while len(_feed_cache) >= FEED_CACHE_MAX:
        oldest = min(_feed_cache, key=lambda u: _feed_cache[u][0])
        del _feed_cache[oldest]
    _feed_cache[url] = (now, result)


def _parse_feed(xml: str, max_episodes: int) -> dict:
    """Parse an RSS/Atom document; a document we cannot understand is a 422."""
    try:
        return parse_feed(xml, max_episodes)
    except FeedError as exc:
        logger.warning("music: podcast feed rejected: %s", exc)
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def fetch_feed(url: str, max_episodes: int) -> dict:
    # Caller validates the URL (see the router's _validate_feed_url) — bad
    # targets never reach here.
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "EthosMusic/1.0 (podcast player; via EthOS NAS)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if getattr(resp, "status", 200) >= 400:
            raise HTTPException(status_code=502, detail=f"HTTP {resp.status} — feed niedostępny")
        raw = resp.read(5 * 1024 * 1024)
    try:
        xml_text = raw.decode("utf-8", errors="replace")
    except Exception:
        xml_text = ""
    return _parse_feed(xml_text, max_episodes)


async def feed_response(url: str, limit: int, fetch_fn) -> dict:
    """Fetch + parse a public RSS/Atom feed (proxy for the web client).

    Auth-gated at the router; results cached in memory for 10 minutes.
    ``fetch_fn`` is passed in so the router keeps its test-pinned
    ``_fetch_feed_sync`` seam.
    """
    limit = max(1, min(int(limit), 50))

    now = time.time()
    hit = _feed_cache.get(url)
    if hit and now - hit[0] < FEED_CACHE_TTL:
        return {**hit[1], "cached": True}

    try:
        result = await asyncio.to_thread(fetch_fn, url, limit)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("music: feed fetch failed for %s: %s", url, e)
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać feeda: {e}") from e
    # Feed artwork arrives as remote CDN URLs — same-origin relay for <img> (#109).
    if isinstance(result, dict):
        result["cover_url"] = proxy_artwork(result.get("cover_url"))
        for episode in result.get("episodes") or []:
            if isinstance(episode, dict) and episode.get("thumb"):
                episode["thumb"] = proxy_artwork(episode["thumb"])
    _cache_put(url, now, result)
    return {**result, "cached": False}
