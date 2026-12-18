#!/usr/bin/env python3
"""End-to-end test — Photos AI tag integration (#159).

Runs the real app in-process with a temp data dir (the pattern of
tests/test_authz_gaps.py): tokens are minted with the test JWT secret, so no
PAM account is needed. A stub engine HTTP server stands in for the
``ethos-photos-ml`` package where the loopback contract matters.

Covers:
  A. Service level — fetch_tags normalisation, unusable payload →
     PackageCallError, engine not running → PackageUnavailable (the
     graceful-degradation contract the router relies on).
  B. Per-user tag store (tags.json) — persistence, content key, bounded
     eviction, tagged_paths lookup, per-user isolation.
  C. API — GET /api/gallery/items?tag=... filters within the caller's scope;
     private items are never returned even when tagged; composes with q;
     no JWT → 401; another account sees nothing (isolation).
  D. API — GET /api/gallery/tags?path=...: cache-first through the per-user
     store (answers without the engine), miss proxies the engine and persists,
     engine unreachable + nothing cached → 503 engine_unavailable; private /
     .ethos.enc / out-of-scope paths → 404.

Self-cleaning: throwaway DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_gallery_tags.py
"""

import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-tags-"))

# Isolate state before any backend import resolves settings.DATA_DIR.
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "tags-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import gallery as g  # noqa: E402
from backend.services import package_client, path_scope, photos_ml_service  # noqa: E402

client = TestClient(app)

USER = "tags-tester"  # plain user — scope/filter tests (paths need not exist)
OTHER = "tags-other"  # second user — per-user isolation
ADMIN = "tagadmin"  # admin — engine/cache endpoint tests with a real file

HOME = path_scope.home_dir(USER)

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def hdrs(username: str, role: str = "user") -> dict:
    token = _create_token("1", username, role)
    return {"Authorization": "Bearer " + token}


# ── stub engine (stands in for the ethos-photos-ml package service) ─────────

_TAG_PAYLOAD: dict = {}


class _StubEngine(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler API
        route, _, query = self.path.partition("?")
        if route != "/tags":
            self.send_error(404)
            return
        params = urllib.parse.parse_qs(query)
        if not params.get("path"):
            self._reply(200, {"count": 0})
            return
        payload = dict(_TAG_PAYLOAD)
        payload.setdefault("path", params["path"][0])
        self._reply(payload.get("_status", 200), payload)

    def _reply(self, status: int, body: dict):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):  # noqa: A002 — silence per-request logs
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_ORIG_AVAILABLE = package_client.is_available
_ORIG_PORT = package_client.service_port


class _StubbedEngine:
    """Points package_client at a local stub server; restores lookups on exit."""

    def __init__(self, payload: dict | None = None):
        self.payload = payload if payload is not None else {"tags": ["Dog", " Park "], "cached": False}

    def __enter__(self):
        _TAG_PAYLOAD.clear()
        _TAG_PAYLOAD.update(self.payload)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), _StubEngine)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        package_client.is_available = lambda pkg_id: True
        package_client.service_port = lambda pkg_id: self.server.server_address[1]
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT


# ── A. service level: fetch_tags against the stub engine ────────────────────


def test_fetch_tags():
    with _StubbedEngine({"tags": ["Dog", " Park ", "", "lake"], "cached": False, "computed_at": 111.0}):
        result = photos_ml_service.fetch_tags("/home/u/a.jpg")
        check(
            "fetch_tags: normalises payload (lowercase, strip, drops empties)",
            result["tags"] == ["dog", "park", "lake"] and result["cached"] is False and result["computed_at"] == 111.0,
            str(result),
        )

    with _StubbedEngine({"tags": "nope"}):  # unusable payload → PackageCallError
        try:
            photos_ml_service.fetch_tags("/home/u/a.jpg")
            check("fetch_tags: unusable payload rejected", False, "no exception")
        except package_client.PackageCallError:
            check("fetch_tags: unusable payload rejected", True)

    package_client.is_available = lambda pkg_id: False  # not running → PackageUnavailable
    try:
        photos_ml_service.fetch_tags("/home/u/a.jpg")
        check("fetch_tags: engine unavailable raises", False, "no exception")
    except package_client.PackageUnavailable:
        check("fetch_tags: engine unavailable raises", True)
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT


# ── B. per-user tag store ────────────────────────────────────────────────────


def test_tag_store():
    photos_ml_service.cache_tags(USER, os.path.join(HOME, "a.jpg"), ["Dog", " Park "], 100.0, "k1")
    cache = photos_ml_service.load_tag_cache(USER)
    entry = cache.get(os.path.join(HOME, "a.jpg")) or {}
    check(
        "store: persisted + normalised with content key",
        entry.get("tags") == ["dog", "park"] and entry.get("key") == "k1" and entry.get("computed_at") == 100.0,
        str(entry),
    )
    check(
        "store: tagged_paths is case-insensitive exact match",
        photos_ml_service.tagged_paths(USER, "DOG") == {os.path.join(HOME, "a.jpg")}
        and photos_ml_service.tagged_paths(USER, "dog park") == set()
        and photos_ml_service.tagged_paths(USER, "") == set(),
    )
    check("store: per-user isolation", photos_ml_service.tagged_paths(OTHER, "dog") == set())

    # bounded eviction: seed past the cap, one more write must trim to the cap
    seed_user = "tags-cap"
    store = photos_ml_service._tag_store(seed_user)
    now = time.time()
    seeded = {
        f"/seed/{i}.jpg": {"tags": ["x"], "computed_at": now - (photos_ml_service.TAG_CACHE_MAX - i), "key": ""}
        for i in range(photos_ml_service.TAG_CACHE_MAX + 10)
    }
    store.save({"version": 1, "paths": seeded})
    photos_ml_service.cache_tags(seed_user, "/seed/new.jpg", ["x"], now, "")
    trimmed = photos_ml_service.load_tag_cache(seed_user)
    check(
        "store: bounded eviction keeps TAG_CACHE_MAX entries (newest first)",
        len(trimmed) == photos_ml_service.TAG_CACHE_MAX
        and os.path.join(HOME, "a.jpg") not in trimmed
        and "/seed/new.jpg" in trimmed,
        f"len={len(trimmed)}",
    )


# ── C. API: /items?tag= filter + scope/privacy ───────────────────────────────


def _seed_index(username: str, items: list):
    g._library(username).state["items"] = items
    g._library(username).state["scanned_at"] = time.time()


def test_items_tag_filter():
    a_path = os.path.join(HOME, "a.jpg")
    b_path = os.path.join(HOME, "b.jpg")
    secret_path = os.path.join(HOME, "secret.jpg")
    _seed_index(
        USER,
        [
            {"path": a_path, "name": "a.jpg", "folder": HOME, "size": 1, "modified": 1.0, "type": "image"},
            {"path": b_path, "name": "b.jpg", "folder": HOME, "size": 1, "modified": 2.0, "type": "image"},
            {
                "path": secret_path,
                "name": "secret.jpg",
                "folder": HOME,
                "size": 1,
                "modified": 3.0,
                "type": "image",
                "private": True,
            },
        ],
    )
    photos_ml_service.cache_tags(USER, a_path, ["dog"], 100.0, "")
    photos_ml_service.cache_tags(USER, secret_path, ["dog"], 100.0, "")  # tagged but private

    r = client.get("/api/gallery/items", params={"tag": "dog"}, headers=hdrs(USER))
    body = r.json() if r.status_code == 200 else {}
    paths = [it["path"] for it in body.get("items", [])]
    check(
        "items?tag=dog: only the tagged visible item, private never included",
        r.status_code == 200 and body.get("total") == 1 and paths == [a_path],
        f"HTTP {r.status_code} total={body.get('total')} paths={paths}",
    )

    r = client.get("/api/gallery/items", params={"tag": "Dog"}, headers=hdrs(USER))
    check(
        "items?tag=Dog: case-insensitive", r.status_code == 200 and r.json().get("total") == 1, f"HTTP {r.status_code}"
    )

    r = client.get("/api/gallery/items", params={"tag": "cat"}, headers=hdrs(USER))
    check(
        "items?tag=cat: unknown tag → empty",
        r.status_code == 200 and r.json().get("total") == 0,
        f"HTTP {r.status_code}",
    )

    r = client.get("/api/gallery/items", params={"q": "b", "tag": "dog"}, headers=hdrs(USER))
    check(
        "items?q=b&tag=dog: composes with free-text search",
        r.status_code == 200 and r.json().get("total") == 0,
        f"HTTP {r.status_code}",
    )

    r = client.get("/api/gallery/items", params={"tag": "dog"}, headers=hdrs(OTHER))
    check(
        "items?tag=dog: another account sees nothing (isolation)",
        r.status_code == 200 and r.json().get("total") == 0,
        f"HTTP {r.status_code}",
    )

    r = client.get("/api/gallery/items", params={"tag": "dog"})
    check("items?tag=dog without JWT → 401", r.status_code == 401, f"HTTP {r.status_code}")


# ── D. API: /tags endpoint (cache-first, engine on miss, privacy gates) ─────


def test_tags_endpoint():
    photo = DATA / "photo.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64)  # any bytes — only stat matters here
    other = DATA / "other.jpg"  # exists in no store, engine down → 503 path

    r = client.get("/api/gallery/tags", params={"path": str(photo)}, headers=hdrs(ADMIN, "admin"))
    check("tags without JWT → 401", client.get("/api/gallery/tags", params={"path": str(photo)}).status_code == 401, "")

    # miss → engine proxied, result persisted per user
    with _StubbedEngine({"tags": ["dog", "park"], "cached": False, "computed_at": 222.0}):
        r = client.get("/api/gallery/tags", params={"path": str(photo)}, headers=hdrs(ADMIN, "admin"))
        body = r.json() if r.status_code == 200 else {}
        check(
            "tags: engine miss returns suggestions",
            r.status_code == 200 and body.get("tags") == ["dog", "park"] and body.get("cached") is False,
            f"HTTP {r.status_code} {body}",
        )
    entry = photos_ml_service.load_tag_cache(ADMIN).get(str(photo)) or {}
    check(
        "tags: suggestion persisted in the per-user store",
        entry.get("tags") == ["dog", "park"] and bool(entry.get("key")),
        str(entry),
    )

    # cache-first: engine down, but the store still answers (AC1 persistence)
    package_client.is_available = lambda pkg_id: False
    try:
        r = client.get("/api/gallery/tags", params={"path": str(photo)}, headers=hdrs(ADMIN, "admin"))
        body = r.json() if r.status_code == 200 else {}
        check(
            "tags: cache answers without the engine (cached=true)",
            r.status_code == 200 and body.get("cached") is True and body.get("tags") == ["dog", "park"],
            f"HTTP {r.status_code} {body}",
        )

        # nothing cached + engine down → 503, never a crash
        r = client.get("/api/gallery/tags", params={"path": str(other)}, headers=hdrs(ADMIN, "admin"))
        check(
            "tags: engine unreachable + no cache → 503 engine_unavailable",
            r.status_code == 503 and r.json().get("detail") == "engine_unavailable",
            f"HTTP {r.status_code}",
        )
    finally:
        package_client.is_available = _ORIG_AVAILABLE
        package_client.service_port = _ORIG_PORT

    # privacy gates: private-flagged, encrypted-at-rest and out-of-scope → 404
    r = client.get("/api/gallery/tags", params={"path": str(photo) + g.ENC_SUFFIX}, headers=hdrs(ADMIN, "admin"))
    check("tags: .ethos.enc path → 404", r.status_code == 404, f"HTTP {r.status_code}")

    _seed_index(
        ADMIN,
        [
            {
                "path": str(photo),
                "name": "photo.jpg",
                "folder": str(DATA),
                "size": 1,
                "modified": 1.0,
                "type": "image",
                "private": True,
            }
        ],
    )
    try:
        r = client.get("/api/gallery/tags", params={"path": str(photo)}, headers=hdrs(ADMIN, "admin"))
        check("tags: private-flagged item → 404 (never exposed)", r.status_code == 404, f"HTTP {r.status_code}")
    finally:
        _seed_index(ADMIN, [])

    r = client.get("/api/gallery/tags", params={"path": "/etc/passwd"}, headers=hdrs(USER))
    check("tags: out-of-scope path → 404 for a plain user", r.status_code == 404, f"HTTP {r.status_code}")


def main() -> int:
    try:
        test_fetch_tags()
        test_tag_store()
        test_items_tag_filter()
        test_tags_endpoint()
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
