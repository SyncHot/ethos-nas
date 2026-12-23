#!/usr/bin/env python3
"""Photos ML service tests (#157) — loopback client + per-user name store.

No server and no real ML engine: a stub engine HTTP server on a free port
stands in for the ``ethos-photos-ml`` package and ``package_client``'s
availability/port lookups are pointed at it. Covers:

  A. fetch_clusters — normalisation, unusable payload → PackageCallError,
     not-installed/not-running → PackageUnavailable (the graceful-degradation
     contract the gallery router relies on).
  A2. fetch_sharpness (#177) — same contract for the engine's /sharpness
     route: normalised {path, sharpness, blurry, computed_at}, unusable or
     non-numeric payload → PackageCallError, engine down → PackageUnavailable.
  A3. Explicit ML scan + status (#405) — fetch_status normalisation,
     start_ml_scan feeds only visible paths / starts sharpness regardless /
     409 busy / 503 unavailable / empty-library no-op, rescan no longer feeds
     the engine, ml_status counters.
  B. faces.json persistence — upsert/rename/clear through json_store; names
     survive a "restart" (a fresh load of the same file).
  C. Content-based matching — engine cluster ids are positional per scan, so a
     future detection group sharing ≥1 photo inherits the name; no overlap →
     unnamed; equal overlap → most recently named.
  D. Router visibility filter (gallery._faces_visible) — private-flagged,
     .ethos.enc and out-of-scope members are excluded for a non-admin identity.

Self-cleaning: state lives in a temp DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_photos_ml_service.py
"""

import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate state before any backend import resolves settings.DATA_DIR.
_OWN_DATA = not os.environ.get("ETHOS_DATA_DIR")
if _OWN_DATA:
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-photosml-")

from backend.services import package_client, path_scope, photos_ml_service  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


# ── stub engine (stands in for the ethos-photos-ml package service) ─────────

_CLUSTERS: list = []
_SHARPNESS: dict = {}
_SCANNED: list = []  # path batches received by POST /scan + /tag-scan (#381)
_STATUS: dict = {"state": "idle", "processed": 0, "total": 0, "images": 0, "tagged_images": 0}  # GET /status (#405)


class _StubEngine(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        route, _, query = self.path.partition("?")
        if route == "/clusters":
            body = {"clusters": _CLUSTERS}
        elif route == "/status":
            body = dict(_STATUS)
        elif route == "/sharpness":
            params = urllib.parse.parse_qs(query)
            body = dict(_SHARPNESS)
            body.setdefault("path", params["path"][0] if params.get("path") else "")
        else:
            self.send_error(404)
            return
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler API (#381)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        paths = body.get("paths") if isinstance(body, dict) else None
        if self.path not in ("/scan", "/tag-scan") or not isinstance(paths, list):
            self.send_error(404)
            return
        _SCANNED.extend(paths)
        payload = json.dumps({"accepted": len(paths)}).encode()
        self.send_response(202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_ORIG_AVAILABLE = package_client.is_available
_ORIG_PORT = package_client.service_port


class _StubbedEngine:
    """Points package_client at a local stub server; restores the lookups on exit."""

    def __init__(self, handler=_StubEngine):
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        port = self._server.server_address[1]
        package_client.is_available = lambda pkg_id: True
        package_client.service_port = lambda pkg_id: port
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT


# ── A. engine client ────────────────────────────────────────────────────────


class _BadEngine(_StubEngine):
    """Answers /clusters with an unusable payload."""

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        payload = b'{"clusters": "nope"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass


def test_fetch_clusters():
    with _StubbedEngine():
        _CLUSTERS[:] = [
            {
                "id": 1,
                "representative": "/home/u/a.jpg",
                "size": 2,
                "faces": 3,
                "members": ["/home/u/a.jpg", "/home/u/b.jpg"],
            },
            "not-a-dict",  # ignored
            {"id": 2, "representative": "/home/u/c.jpg", "members": None},
        ]
        clusters = photos_ml_service.fetch_clusters()
        check(
            "fetch: normalises engine payload",
            len(clusters) == 2
            and clusters[0]["members"] == ["/home/u/a.jpg", "/home/u/b.jpg"]
            and clusters[1]["members"] == [],
            str(clusters),
        )

    # unusable payload → PackageCallError (router degrades, never crashes)
    with _StubbedEngine(_BadEngine):
        try:
            photos_ml_service.fetch_clusters()
            check("fetch: unusable payload rejected", False, "no exception")
        except package_client.PackageCallError:
            check("fetch: unusable payload rejected", True)

    # not installed / not running → PackageUnavailable (graceful degradation)
    package_client.is_available = lambda pkg_id: False
    try:
        photos_ml_service.fetch_clusters()
        check("fetch: engine unavailable raises", False, "no exception")
    except package_client.PackageUnavailable:
        check("fetch: engine unavailable raises", True)
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT


def test_fetch_sharpness():
    """#177 — the /sharpness client contract the gallery analysis pass relies on."""
    with _StubbedEngine():
        _SHARPNESS.clear()
        _SHARPNESS.update({"sharpness": 42.5, "blurry": True, "computed_at": 300.0})
        result = photos_ml_service.fetch_sharpness("/home/u/a.jpg")
        check(
            "fetch_sharpness: normalises engine payload",
            result["path"] == "/home/u/a.jpg"
            and result["sharpness"] == 42.5
            and result["blurry"] is True
            and result["computed_at"] == 300.0,
            str(result),
        )
        # integer scores and a missing `blurry` flag still normalise cleanly
        _SHARPNESS.clear()
        _SHARPNESS.update({"sharpness": 7})
        result = photos_ml_service.fetch_sharpness("/home/u/b.jpg")
        check(
            "fetch_sharpness: int score coerced, blurry defaults False",
            result["sharpness"] == 7.0 and result["blurry"] is False,
            str(result),
        )

    # missing / non-numeric score → PackageCallError (router skips the photo)
    with _StubbedEngine():
        _SHARPNESS.clear()  # no sharpness key at all
        try:
            photos_ml_service.fetch_sharpness("/home/u/a.jpg")
            check("fetch_sharpness: missing score rejected", False, "no exception")
        except package_client.PackageCallError:
            check("fetch_sharpness: missing score rejected", True)
        _SHARPNESS.clear()
        _SHARPNESS.update({"sharpness": "nope"})
        try:
            photos_ml_service.fetch_sharpness("/home/u/a.jpg")
            check("fetch_sharpness: non-numeric score rejected", False, "no exception")
        except package_client.PackageCallError:
            check("fetch_sharpness: non-numeric score rejected", True)

    # not installed / not running → PackageUnavailable (graceful degradation)
    package_client.is_available = lambda pkg_id: False
    try:
        photos_ml_service.fetch_sharpness("/home/u/a.jpg")
        check("fetch_sharpness: engine unavailable raises", False, "no exception")
    except package_client.PackageUnavailable:
        check("fetch_sharpness: engine unavailable raises", True)
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT
        _SHARPNESS.clear()


# ── B/C. name store + content-based matching ────────────────────────────────

USER = "photosml-tester"


def test_name_persistence():
    entry = photos_ml_service.upsert_name(USER, "Anna", ["/home/u/a.jpg", "/home/u/b.jpg"], "/home/u/a.jpg")
    check("store: upsert returns entry", entry["name"] == "Anna" and len(entry["members"]) == 2)
    named = photos_ml_service.load_named(USER)
    check("store: name persisted", len(named) == 1 and named[0]["name"] == "Anna")

    # rename of the same person (overlapping members) replaces, never duplicates
    photos_ml_service.upsert_name(USER, "Anna K.", ["/home/u/b.jpg", "/home/u/c.jpg"], "/home/u/b.jpg")
    named = photos_ml_service.load_named(USER)
    check("store: rename replaces overlapping entry", len(named) == 1 and named[0]["name"] == "Anna K.")

    # a different person stays separate
    photos_ml_service.upsert_name(USER, "Piotr", ["/home/u/d.jpg"], "/home/u/d.jpg")
    check("store: distinct member set kept separate", len(photos_ml_service.load_named(USER)) == 2)

    # clear removes exactly the matching entry
    removed = photos_ml_service.clear_name(USER, ["/home/u/d.jpg"])
    left = photos_ml_service.load_named(USER)
    check("store: clear removes matching name", removed and len(left) == 1 and left[0]["name"] == "Anna K.")
    check("store: clear of unknown members is a no-op", photos_ml_service.clear_name(USER, ["/home/u/zz.jpg"]) is False)

    # per-user isolation: another user sees nothing
    check("store: names are per-user", photos_ml_service.load_named("someone-else") == [])


def test_match_name():
    named = photos_ml_service.load_named(USER)  # one entry: Anna K. on b+c
    # future detection sharing photo b inherits the name (id may have shifted)
    match = photos_ml_service.match_name(["/home/u/b.jpg", "/home/u/e.jpg"], named)
    check("match: shared member inherits name", bool(match) and match["name"] == "Anna K.")
    # no overlap → unnamed
    check("match: no overlap stays unnamed", photos_ml_service.match_name(["/home/u/x.jpg"], named) is None)
    # equal overlap → most recently named wins
    photos_ml_service.upsert_name(USER, "Stary", ["/home/u/b.jpg"], "/home/u/b.jpg")
    photos_ml_service.upsert_name(USER, "Nowy", ["/home/u/c.jpg"], "/home/u/c.jpg")
    import time as _t

    _t.sleep(0.01)
    photos_ml_service.upsert_name(USER, "Najnowszy", ["/home/u/b.jpg", "/home/u/c.jpg"], "/home/u/b.jpg")
    match = photos_ml_service.match_name(["/home/u/b.jpg", "/home/u/c.jpg"], photos_ml_service.load_named(USER))
    check("match: tie broken by most recent", bool(match) and match["name"] == "Najnowszy")


# ── D. router visibility filter ─────────────────────────────────────────────


def test_faces_visible():
    from backend.routers import gallery as gallery_mod

    username = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "tester"
    home = path_scope.home_dir(username)
    check("visible: home directory resolved", bool(home), f"home={home!r}")

    # _IndexState is per-identity (delegates to the caller's library), so the
    # fake index must be installed inside the same scope the filter runs in.
    members = [
        os.path.join(home, "zdjecie.jpg"),  # in scope, visible
        os.path.join(home, "tajne" + gallery_mod.ENC_SUFFIX),  # encrypted at rest
        os.path.join(home, "privatna.jpg"),  # private flag in the index
        "/etc/passwd",  # outside the user's scope
        "",  # empty path
    ]
    fake_items = [
        {"path": os.path.join(home, "privatna.jpg"), "private": True},
        {"path": "/mnt/data/zwykly.jpg"},
    ]
    with path_scope.identity_scope(username, "user"):
        gallery_mod._index_state["items"] = fake_items
        visible = gallery_mod._faces_visible(members)
    check(
        "visible: keeps only in-scope, non-private members",
        visible == [os.path.join(home, "zdjecie.jpg")],
        str(visible),
    )

    # admin identity sees everything that is not private/encrypted
    with path_scope.identity_scope("root-test", "admin"):
        gallery_mod._index_state["items"] = fake_items
        visible_admin = gallery_mod._faces_visible(members)
    check(
        "visible: admin scope keeps non-private members",
        "/etc/passwd" in visible_admin
        and all(p.endswith(gallery_mod.ENC_SUFFIX) is False for p in visible_admin)
        and os.path.join(home, "privatna.jpg") not in visible_admin,
        str(visible_admin),
    )

    with path_scope.identity_scope(username, "user"):
        gallery_mod._index_state["items"] = []


def test_push_scan():
    """#381 — the POST /scan + /tag-scan client contract (feed after rescan)."""
    with _StubbedEngine():
        _SCANNED.clear()
        accepted = photos_ml_service.push_scan(["/home/u/a.jpg", "/home/u/b.jpg"])
        check("push_scan: returns engine accepted count", accepted == 2, str(accepted))
        check("push_scan: engine received the paths", _SCANNED == ["/home/u/a.jpg", "/home/u/b.jpg"], str(_SCANNED))
        _SCANNED.clear()
        accepted = photos_ml_service.push_tag_scan(["/home/u/c.jpg"])
        check("push_tag_scan: routes to /tag-scan", accepted == 1 and _SCANNED == ["/home/u/c.jpg"], str(_SCANNED))

    # unusable payload → PackageCallError (caller degrades, never crashes)
    class _BadScanEngine(_StubEngine):
        def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler API
            payload = b'{"accepted": "lots"}'
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):  # noqa: A002
            pass

    with _StubbedEngine(_BadScanEngine):
        try:
            photos_ml_service.push_scan(["/home/u/a.jpg"])
            check("push_scan: unusable payload rejected", False, "no exception")
        except package_client.PackageCallError:
            check("push_scan: unusable payload rejected", True)

    # busy engine (409) → PackageCallError — the rescan feed must degrade
    class _BusyScanEngine(_StubEngine):
        def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler API
            self.send_error(409, "scan already running")

        def log_message(self, fmt, *args):  # noqa: A002
            pass

    with _StubbedEngine(_BusyScanEngine):
        try:
            photos_ml_service.push_scan(["/home/u/a.jpg"])
            check("push_scan: busy engine (409) raises", False, "no exception")
        except package_client.PackageCallError:
            check("push_scan: busy engine (409) raises", True)

    # not installed / not running → PackageUnavailable (graceful degradation)
    package_client.is_available = lambda pkg_id: False
    try:
        photos_ml_service.push_scan(["/home/u/a.jpg"])
        check("push_scan: engine unavailable raises", False, "no exception")
    except package_client.PackageUnavailable:
        check("push_scan: engine unavailable raises", True)
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT
        _SCANNED.clear()


def _seed_library(username: str) -> dict:
    """Insert one row per visibility class into the caller's library index.

    Returns {visible, private, encrypted, outside, video} paths. Static SQL
    with fully bound parameters — no string interpolation.
    """
    from backend.services import gallery_index, gallery_ml

    home = path_scope.home_dir(username)
    paths = {
        "visible": os.path.join(home, "widoczne.jpg"),
        "private": os.path.join(home, "prywatna.jpg"),
        "encrypted": os.path.join(home, "zaszyfrowane" + gallery_ml.ENC_SUFFIX),
        "outside": "/etc/passwd.jpg",
        "video": os.path.join(home, "film.mp4"),
    }
    lib = gallery_index._library(username)
    conn = gallery_index._db_connect(lib.db_path)
    try:
        conn.execute("DELETE FROM media")
        rows = [
            (paths["visible"], "widoczne.jpg", home, 10, 1.0, "image", 0),
            (paths["private"], "prywatna.jpg", home, 10, 1.0, "image", 1),
            (paths["encrypted"], "zaszyfrowane.enc", home, 10, 1.0, "image", 0),
            (paths["outside"], "passwd.jpg", "/etc", 10, 1.0, "image", 0),
            (paths["video"], "film.mp4", home, 10, 1.0, "video", 0),
        ]
        for path_, name_, folder_, size_, mtime_, type_, private_ in rows:
            conn.execute(
                "INSERT INTO media(path,name,folder,size,mtime,type,private) VALUES(?,?,?,?,?,?,?)",
                (path_, name_, folder_, size_, mtime_, type_, private_),
            )
        conn.commit()
    finally:
        conn.close()
    return paths


class _BusyStatusEngine(_StubEngine):
    """Reports a face scan already running (GET /status state=scanning)."""

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        payload = json.dumps({"state": "scanning", "processed": 3, "total": 10, "images": 7}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass


def test_fetch_status():
    """#405 — fetch_status normalises the engine /status snapshot."""
    _STATUS.update(
        {
            "state": "scanning",
            "processed": 2,
            "total": 5,
            "images": 7,
            "tagged_images": 3,
            "last_run_at": 123.0,
            "last_error": "",
        }
    )
    try:
        with _StubbedEngine():
            status = photos_ml_service.fetch_status()
            check(
                "fetch_status: normalised snapshot",
                status
                == {
                    "state": "scanning",
                    "processed": 2,
                    "total": 5,
                    "images": 7,
                    "tagged_images": 3,
                    "last_run_at": 123.0,
                    "last_error": "",
                },
                str(status),
            )

        class _ListEngine(_StubEngine):
            def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
                payload = b'["not", "a", "dict"]'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
                pass

        with _StubbedEngine(_ListEngine):
            try:
                photos_ml_service.fetch_status()
                check("fetch_status: unusable payload raises", False, "no exception")
            except package_client.PackageCallError:
                check("fetch_status: unusable payload raises", True)
    finally:
        _STATUS.update({"state": "idle", "processed": 0, "total": 0, "images": 0, "tagged_images": 0})


def test_explicit_scan():
    """#405 — POST /ml/scan feeds only visible paths and always starts sharpness.

    Replaces the #381 post-rescan feed: private, .ethos.enc, out-of-scope and
    non-image rows must NEVER reach the engine; a busy engine answers 409 and
    an absent one 503 — with the sharpness pass started in BOTH cases; an empty
    library is a successful no-op (fed=0).
    """
    import asyncio

    from fastapi import HTTPException

    from backend.services import gallery_ml

    username = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "tester"
    paths = _seed_library(username)
    spawned: list = []

    def _spawn(coro, name=None):
        spawned.append(name)
        coro.close()  # the pass itself is covered by its own tests (#177)

    with _StubbedEngine():
        _SCANNED.clear()
        result = asyncio.run(gallery_ml.start_ml_scan(username, "user", _spawn))
        check("scan: only the visible in-scope image reaches the engine", _SCANNED == [paths["visible"]], str(_SCANNED))
        check("scan: sharpness pass started", spawned == ["gallery-sharpness-scan"], str(spawned))
        check("scan: response counts fed/accepted", result["fed"] == 1 and result["accepted"] == 1, str(result))

    # busy engine → 409 scan_busy, sharpness still started (independent of feed)
    spawned.clear()
    with _StubbedEngine(_BusyStatusEngine):
        try:
            asyncio.run(gallery_ml.start_ml_scan(username, "user", _spawn))
            check("scan: busy engine raises 409", False, "no exception")
        except HTTPException as exc:
            check(
                "scan: busy engine → 409 scan_busy",
                exc.status_code == 409 and exc.detail == "scan_busy",
                f"{exc.status_code}/{exc.detail}",
            )
        check("scan: sharpness started even when the feed is busy", spawned == ["gallery-sharpness-scan"], str(spawned))

    # engine absent → 503 engine_unavailable (sharpness spawn still attempted)
    spawned.clear()
    package_client.is_available = lambda pkg_id: False
    try:
        asyncio.run(gallery_ml.start_ml_scan(username, "user", _spawn))
        check("scan: engine unavailable raises 503", False, "no exception")
    except HTTPException as exc:
        check(
            "scan: engine unavailable → 503",
            exc.status_code == 503 and exc.detail == "engine_unavailable",
            f"{exc.status_code}/{exc.detail}",
        )
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT
        _SCANNED.clear()

    # empty library → ok, fed=0, sharpness still started
    spawned.clear()
    empty_user = username + "-empty405"
    with _StubbedEngine():
        _SCANNED.clear()
        result = asyncio.run(gallery_ml.start_ml_scan(empty_user, "user", _spawn))
        check(
            "scan: empty library is a successful no-op",
            result["ok"] and result["fed"] == 0 and result["accepted"] == 0 and not _SCANNED,
            str(result),
        )
        check("scan: sharpness started for an empty library too", spawned == ["gallery-sharpness-scan"], str(spawned))


def test_rescan_does_not_feed_engine():
    """#405 regression — a rescan must NOT POST /scan nor start sharpness.

    The #381 post-rescan feed was removed: analysis is an explicit action now,
    so an engine installed after the last rescan can be fed via /ml/scan.
    """
    import asyncio

    from backend.services import gallery_index, gallery_ml, path_scope

    username = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "tester"
    _seed_library(username)

    spawned: list = []
    orig_identity = path_scope.current_identity
    orig_scan = gallery_index._do_scan
    orig_sharpness = gallery_ml.start_sharpness_scan

    async def _sharp_spy(user, spawn, role="user"):
        spawned.append("sharpness")
        return {"ok": True}

    try:
        path_scope.current_identity = lambda: (username, "user")
        gallery_index._do_scan = lambda cfg, name, role: None  # no filesystem walk
        gallery_ml.start_sharpness_scan = _sharp_spy
        with _StubbedEngine():
            _SCANNED.clear()
            asyncio.run(gallery_index._run_rescan())
            check("rescan: no POST /scan during rescan", _SCANNED == [], str(_SCANNED))
            check("rescan: sharpness pass not started", spawned == [], str(spawned))
    finally:
        path_scope.current_identity = orig_identity
        gallery_index._do_scan = orig_scan
        gallery_ml.start_sharpness_scan = orig_sharpness
        _SCANNED.clear()


def test_ml_status():
    """#405 — GET /ml/status reports engine/faces/sharpness/analysis counters."""
    import asyncio

    from backend.services import gallery_index, gallery_ml, user_data

    username = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "tester"
    paths = _seed_library(username)
    # Mark the visible image as scored → analysis: 1 scored, 0 unscored.
    lib = gallery_index._library(username)
    conn = gallery_index._db_connect(lib.db_path)
    try:
        conn.execute("UPDATE media SET sharpness=42.0 WHERE path=?", (paths["visible"],))
        conn.commit()
    finally:
        conn.close()

    orig_username = user_data.current_username
    user_data.current_username = lambda: username
    _STATUS.update({"state": "scanning", "processed": 2, "total": 5, "images": 7, "tagged_images": 3})
    try:
        with _StubbedEngine():
            status = asyncio.run(gallery_ml.ml_status())
            check(
                "status: engine.available + snapshot",
                status["engine"]["available"] is True
                and status["engine"]["state"] == "scanning"
                and status["engine"]["images"] == 7,
                str(status["engine"]),
            )
            check(
                "status: faces progress from the engine job",
                status["faces"] == {"state": "scanning", "processed": 2, "total": 5},
                str(status["faces"]),
            )
            check(
                "status: sharpness block present",
                set(status["sharpness"]) == {"scanning", "total", "done", "errors"},
                str(status["sharpness"]),
            )
            # Counters cover every indexed non-private/non-enc image (a real
            # library only holds in-scope paths — the /etc row is test-only).
            check(
                "status: analysis counts (private/enc/video excluded)",
                status["analysis"] == {"images": 2, "scored": 1, "unscored": 1, "needs_analysis": True},
                str(status["analysis"]),
            )

        # engine absent → graceful degradation, index counters still accurate
        package_client.is_available = lambda pkg_id: False
        try:
            status = asyncio.run(gallery_ml.ml_status())
            check(
                "status: engine unavailable degrades",
                status["engine"]["available"] is False
                and status["faces"]["state"] == "unavailable"
                and status["analysis"]["images"] == 2,
                str(status),
            )
        finally:
            package_client.is_available = _ORIG_AVAILABLE
            package_client.service_port = _ORIG_PORT
    finally:
        user_data.current_username = orig_username
        _STATUS.update({"state": "idle", "processed": 0, "total": 0, "images": 0, "tagged_images": 0})


def main() -> int:
    try:
        test_fetch_clusters()
        test_fetch_sharpness()
        test_push_scan()
        test_fetch_status()
        test_explicit_scan()
        test_rescan_does_not_feed_engine()
        test_ml_status()
        test_name_persistence()
        test_match_name()
        test_faces_visible()
    finally:
        if _OWN_DATA:
            shutil.rmtree(os.environ.get("ETHOS_DATA_DIR", ""), ignore_errors=True)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
