"""EthOS NAS — Gallery facets service (filter/sort/facet computation).

Extracted from `backend/routers/gallery.py` (#193, slice 2/3 of #22) so the
item filtering/sorting and the facet data logic follow the repo rule "new
logic lives in backend/services/" — the router keeps the HTTP handlers (auth,
path scope, query parsing) plus thin delegation. API responses are unchanged;
this is a pure code move.

Ownership decisions (recorded per the ticket):
- Album lookup is **injected**: `_apply_view_filters` takes `find_album` /
  `album_paths` callables instead of importing them, because the albums store
  still lives in the router until slice 3 (#194) moves it. The service never
  imports routers.
- `_scoped_items` receives the item list as a parameter (the router passes
  `_index_state["items"]`) so this module does not reach into the index state.
- `BLURRY_SHARPNESS_MAX` lives here next to its only consumer; the router
  re-exports it so existing test anchors keep working.

What lives here:
- Pure filter/sort helpers: `_filter_items`, `_eff_date`, `_sort_items`,
  `_scoped_items`, `_month_key_local`, `_day_range_local`.
- Shared view filters: `_apply_view_filters` (search + camera + album +
  favourites) and `_apply_tail_filters` (tag + blurry + day chain).
- Facet computations for the data endpoints: `_top_folders` (folder chips),
  `_compute_months` (timeline), `_compute_geo` (map), `_compute_cameras`
  (camera facet), `_compute_calendar` (calendar view).

Run-level constants and stores stay where they are: config in
`services/gallery_index.py`, albums in the router (slice 3).
"""

import logging
import os
from datetime import datetime, timedelta
from typing import Callable, List, Optional
from urllib.parse import quote

from fastapi import HTTPException

from backend.services import gallery_private, photos_ml_service

logger = logging.getLogger("ethos-nas.services.gallery_facets")

# "Blurry" cutoff for the /items?blurry=1 filter (#177): a photo's Laplacian-
# variance sharpness score (persisted per row by the analysis pass) below this
# is low quality. Mirrors the ethos-photos-ml engine's default threshold
# (ethos-packages#53); the index stores the raw score, so the cutoff stays one
# tunable constant here.
BLURRY_SHARPNESS_MAX = 100.0


def _norm_dir(path: str) -> str:
    """Absolute path without a trailing separator ('/' stays '/')."""
    ap = os.path.abspath(os.path.expanduser(path or "/"))
    return ap if ap == "/" else ap.rstrip(os.sep)


def _top_folders(items: List[dict], roots: List[str], base: str = "") -> List[dict]:
    """Immediate child folders that contain media (facet chips).

    `base` empty → children of the configured roots (top-level library view).
    `base` set → children of that folder, so facets drill down correctly at
    any folder depth (previously every view re-listed the roots' children,
    which made sub-folder navigation point back at itself).  A '.' entry means
    media sits directly in `base`.

    Single O(n × len(bases)) pass — keeps the endpoint fast on big libraries.
    """
    bases = [_norm_dir(base)] if base else [_norm_dir(r) for r in roots]
    counts = {}  # (base_idx, child_lower) -> [count, display_name]
    for it in items:
        # Index paths are already absolute — avoid os.path.abspath per item on
        # 10k+ libraries (it dominated the endpoint's request time).
        folder = it["folder"].rstrip(os.sep) or os.sep
        for i, root in enumerate(bases):
            root_key = root.rstrip(os.sep) or os.sep
            if folder == root_key:
                child = "."
            else:
                prefix = root_key if root_key.endswith(os.sep) else root_key + os.sep
                if not folder.startswith(prefix):
                    continue
                # Slice instead of os.path.relpath — relpath normalises the
                # whole path on every call and dominated request time.
                child = folder[len(prefix) :].split(os.sep)[0]
            key = (i, child.lower())
            entry = counts.get(key)
            if entry is None:
                counts[key] = [1, child]
            else:
                entry[0] += 1
            break
    out: List[dict] = []
    for i, root in enumerate(bases):
        kids = {cl: v for (ri, cl), v in counts.items() if ri == i}
        for cl in sorted(kids, key=str.lower):
            count, display = kids[cl]
            full = os.path.join(root, display) if display != "." else root
            out.append({"path": full, "name": display, "count": count})
    return out


def _filter_items(items: List[dict], folder: str, q: str) -> List[dict]:
    """Scope by folder and match the query against name, folder path and
    camera make/model (P0.9 — 'nikon' finds every NIKON shot)."""
    out = []
    ql = (q or "").lower()
    if folder:
        folder_prefix = folder.rstrip("/") + os.sep
        for it in items:
            f = it["folder"]
            if not (f == folder or f.startswith(folder_prefix)):
                continue
            if ql and not (ql in it["name"].lower() or ql in f.lower() or ql in (it.get("camera") or "").lower()):
                continue
            out.append(it)
    else:
        for it in items:
            if ql and not (
                ql in it["name"].lower() or ql in it["folder"].lower() or ql in (it.get("camera") or "").lower()
            ):
                continue
            out.append(it)
    return out


def _eff_date(it: dict) -> float:
    """Effective date for ordering: EXIF taken date when known, else mtime.

    Always returns a float (0.0 when unknown) — values are coerced so a
    malformed entry can never poison the date comparisons/sorting."""
    for v in (it.get("taken"), it.get("modified")):
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


def _sort_items(items: List[dict], sort: str) -> List[dict]:
    spec = {
        "date_desc": (lambda x: _eff_date(x), True),
        "date_asc": (lambda x: _eff_date(x), False),
        "name_asc": (lambda x: x["name"].lower(), False),
        "size_desc": (lambda x: x["size"], True),
    }.get(sort, (lambda x: x["modified"], True))
    key, rev = spec
    # Stable two-pass: tie-break by name first so equal keys stay neat.
    items = sorted(items, key=lambda x: x["name"].lower())
    return sorted(items, key=key, reverse=rev)


def _scoped_items(items: List[dict], folder: str, view_private: bool, include_videos: bool) -> List[dict]:
    """Items visible under a given scope (before search) — shared by /items and /months.

    Mirrors the scoping rules of /items: private items only in the private
    view, recursive folder filter, video toggle. Callers apply `q` on top.
    `items` is passed in by the router (`_index_state["items"]`) so this
    service never reaches into the index state itself.
    """
    items = items or []
    if view_private:
        # Private view honours the same recursive folder filter as normal views,
        # so folder navigation works inside the Private section too.
        scoped = _filter_items([it for it in items if it.get("private")], folder=folder, q="")
    else:
        scoped = _filter_items([it for it in items if not it.get("private")], folder=folder, q="")
    if include_videos is False:
        scoped = [it for it in scoped if it["type"] == "image"]
    return scoped


def _month_key_local(epoch: float) -> str:
    """'YYYY-MM' of an epoch timestamp in *local* time (matches UI date labels)."""
    return datetime.fromtimestamp(epoch or 0.0).strftime("%Y-%m")


def _day_range_local(day: str):
    """'YYYY-MM-DD' → [start, end) epoch range of that local calendar day.

    Returns (None, None) when the argument is empty/unparseable so callers can
    treat it as 'no filter'.
    """
    if not day:
        return None, None
    try:
        first = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None, None
    return first.timestamp(), (first + timedelta(days=1)).timestamp()


def _apply_view_filters(
    items: List[dict],
    q: str = "",
    camera: str = "",
    fav: bool = False,
    album_id: str = "",
    find_album: Optional[Callable[[str], Optional[dict]]] = None,
    album_paths: Optional[Callable[[str], set]] = None,
) -> List[dict]:
    """Search + camera + album + favourites filters shared by the data endpoints.

    Camera is an exact, case-insensitive match on the indexed EXIF make/model
    (the UI sends the facet value verbatim).  It is a separate parameter so it
    composes with free-text search — previously the frontend glued both into a
    single ``q`` string, which could never match anything.

    Album lookup is injected (`find_album`/`album_paths`) because the albums
    store still lives in the router until slice 3 (#194) moves it — services
    must not import routers. An unknown album id is a 404, same as before.
    """
    out = _filter_items(items, "", q)
    cam = (camera or "").strip().lower()
    if cam:
        out = [it for it in out if (it.get("camera") or "").strip().lower() == cam]
    if album_id:
        album = find_album(album_id) if find_album is not None else None
        if album is None:
            raise HTTPException(status_code=404, detail="unknown album")
        aset = album_paths(album_id) if album_paths is not None else set()
        out = [it for it in out if it["path"] in aset]
    if fav:
        out = [it for it in out if it.get("favorite")]
    return out


def _apply_tail_filters(items: List[dict], *, caller: str, tag: str, blurry: bool, day: str) -> List[dict]:
    """Tag + blurry + calendar-day chain shared by both /items branches.

    Runs after `_apply_view_filters` (and after any album path scoping); the
    day filter uses the effective date so EXIF-less items fall back to mtime.
    """
    items = _tag_filter(items, caller, tag)
    if blurry:
        items = _blurry_filter(items)
    dstart, dend = _day_range_local(day)
    if dstart is not None and dend is not None:
        items = [it for it in items if dstart <= _eff_date(it) < dend]
    return items


def _tag_filter(items: List[dict], username: str, tag: str) -> List[dict]:
    """Keep only items whose per-user cached AI suggestions contain `tag` (#159).

    The tag set comes from the caller's own tags.json store — an empty/unknown
    tag yields nothing. Private/out-of-scope items are already excluded by the
    scoping applied before this filter, so a tagged private item can never
    surface through it.
    """
    if not (tag or "").strip():
        return items
    paths = photos_ml_service.tagged_paths(username, tag)
    return [it for it in items if it.get("path") in paths]


def _blurry_filter(items: List[dict]) -> List[dict]:
    """Keep only items the analysis pass scored below BLURRY_SHARPNESS_MAX (#177).

    Unscored items (sharpness NULL — pass not run yet, videos, live-scanned
    ad-hoc folders) never match: the filter answers "which photos are blurry",
    not "which were never checked". Pure index read — no engine call, so it
    can never fail when the ML package is absent (graceful degradation).
    """
    out = []
    for it in items:
        shp = it.get("sharpness")
        if shp is None:
            continue
        try:
            score = float(shp)
        except (TypeError, ValueError):
            continue  # corrupt row value — treat as unscored, never crash
        if score < BLURRY_SHARPNESS_MAX:
            out.append(it)
    return out


def _compute_months(scoped: List[dict]) -> dict:
    """Per-month item counts for the Timeline view.

    Months are keyed in local time so labels match what the grid shows; newest
    month first. Each entry carries the video/image split of the bucket.
    """
    buckets: dict[str, list] = {}
    for it in scoped:
        key = _month_key_local(_eff_date(it))
        b = buckets.get(key)
        if b is None:
            buckets[key] = [1, 0]
        else:
            b[0] += 1
        if it["type"] == "video":
            buckets[key][1] += 1

    months = []
    for key in sorted(buckets, reverse=True):
        count, videos = buckets[key]
        y, m = key.split("-")
        label = datetime(int(y), int(m), 1).strftime("%B %Y")
        months.append({"month": key, "label": label, "count": count, "videos": videos, "images": count - videos})
    return {"months": months}


def _compute_geo(scoped: List[dict], limit: int) -> dict:
    """Geo-tagged items for the map view — bounded, newest first.

    Keeps only items with EXIF GPS (`lat`/`lon`) and never encrypted blobs.
    Returns {total, items} — `total` counts every geo item before the limit;
    the router adds `limit`/`stale` (index-state dependent). `thumb` is a
    ready-to-use thumbnail URL.
    """
    geo = [
        it
        for it in scoped
        if it.get("lat") is not None
        and it.get("lon") is not None
        and not str(it.get("path") or "").endswith(gallery_private.ENC_SUFFIX)
    ]
    total = len(geo)
    ordered = _sort_items(geo, "date_desc")
    page = ordered[:limit]
    return {
        "total": total,
        "items": [
            {
                "path": it["path"],
                "name": it["name"],
                "folder": it["folder"],
                "taken": it.get("taken"),
                "lat": it["lat"],
                "lon": it["lon"],
                "thumb": (
                    f"/api/files/thumbnail?path={quote(it['path'], safe='')}&size=150&v={int(it.get('modified') or 0)}"
                ),
            }
            for it in page
        ],
    }


def _compute_cameras(scoped: List[dict]) -> dict:
    """Distinct camera make/model strings with counts, for the Camera facet.

    Returns [{camera, count}] sorted by count desc, then name asc.
    """
    counts: dict[str, int] = {}
    for it in scoped:
        cam = (it.get("camera") or "").strip()
        if cam:
            counts[cam] = counts.get(cam, 0) + 1
    out = [{"camera": c, "count": n} for c, n in counts.items()]
    out.sort(key=lambda x: (-x["count"], x["camera"].lower()))
    return {"cameras": out}


def _compute_calendar(scoped: List[dict], month: str) -> dict:
    """Per-day item counts for the Calendar view.

    Days are keyed in local time; each day carries up to three sample items so
    the UI can show mini-thumbnails without extra requests. Samples keep date
    order (oldest first). An unparseable `month` raises 400 — same contract as
    the endpoint it replaced.
    """
    try:
        first = datetime.strptime(month, "%Y-%m").replace(day=1)
    except ValueError:
        raise HTTPException(status_code=400, detail="month must be 'YYYY-MM'")
    if first.month == 12:
        nxt_month = datetime(first.year + 1, 1, 1)
    else:
        nxt_month = datetime(first.year, first.month + 1, 1)

    days: dict[str, list] = {}
    for it in scoped:
        d = datetime.fromtimestamp(_eff_date(it))
        if d < first or d >= nxt_month:
            continue
        key = d.strftime("%Y-%m-%d")
        b = days.get(key)
        if b is None:
            b = []
            days[key] = b
        b.append(it)

    out_days = []
    for key in sorted(days):
        items = sorted(days[key], key=_eff_date)
        videos = sum(1 for it in items if it["type"] == "video")
        samples = [
            {"path": it["path"], "name": it["name"], "type": it["type"], "private": bool(it.get("private"))}
            for it in items[:3]
        ]
        out_days.append(
            {"date": key, "count": len(items), "videos": videos, "images": len(items) - videos, "samples": samples}
        )
    return {"month": month, "days": out_days}
