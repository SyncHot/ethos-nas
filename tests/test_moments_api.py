#!/usr/bin/env python3
"""End-to-end test — Moments (Highlights) API (#255).

Runs the real app in-process with a temp data dir (the pattern of
tests/test_gallery_tags.py): tokens are minted with the test JWT secret, so
no PAM account is needed.

Regression (#255): the moments endpoints read the *caller's* gallery library
(``gallery_index._library()`` resolves via ``path_scope.current_identity()``).
The moments router used to be mounted without the ``scope_request``
dependency, so the identity contextvar stayed at its empty default, every
request resolved to the "default" library and /api/moments/* returned empty
feeds while /api/gallery/items served a populated index for the same token.

Covers:
  A. Wiring — the moments router mounts path_scope.scope_request (the guard
     that keeps the identity contextvar published for every request).
  B. API — with a seeded per-user library: /stats, /timeline, /highlights and
     /month return non-empty feeds for the seeding user; private items never
     leak into the curation feed.
  C. Isolation — another account sees empty feeds (per-user libraries).
  D. Auth — no JWT → 401.
  E. Smoke (#115 TG1) — every one of the six moments routes answers with a
     test-user token: /library, /timeline, /highlights, /stats, /month and
     /item/{path}; an unknown item path is a clean 404.

Self-cleaning: throwaway DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_moments_api.py
"""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-moments-"))

# Isolate state before any backend import resolves settings.DATA_DIR.
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "moments-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import moments as m  # noqa: E402
from backend.services import gallery_index as gi  # noqa: E402
from backend.services import path_scope  # noqa: E402

client = TestClient(app)

USER = "moments-tester"
OTHER = "moments-observer"
HOME = path_scope.home_dir(USER)


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def hdrs(username: str, role: str = "user") -> dict:
    token = _create_token("1", username, role)
    return {"Authorization": "Bearer " + token}


def _seed_library(username: str, with_private: bool = False) -> None:
    """Seed one account's gallery library: config + in-memory index.

    Mirrors what a finished rescan leaves behind (populated state + matching
    config signature) so ``_ensure_fresh_index`` does not spawn a walk over
    folders that do not exist on disk in this test.
    """
    lib = gi._library(username)
    cfg = {
        "folders": [{"path": os.path.join(HOME if username == USER else f"/home/{username}", "photos")}],
        "options": {"sort": "date_desc", "include_videos": True, "grid_size": "medium"},
    }
    lib.config_store.save(cfg)
    now = time.time()
    items = [
        {
            "path": os.path.join(HOME if username == USER else f"/home/{username}", "photos", f"p{i}.jpg"),
            "name": f"p{i}.jpg",
            "folder": os.path.join(HOME if username == USER else f"/home/{username}", "photos"),
            "size": 1000 + i,
            "modified": now - i * 3600,
            "type": "image",
            "taken": now - i * 3600,
            "private": False,
            "favorite": False,
        }
        for i in range(5)
    ]
    if with_private:
        items.append(
            {
                "path": os.path.join(HOME, "photos", "secret.jpg"),
                "name": "secret.jpg",
                "folder": os.path.join(HOME, "photos"),
                "size": 2048,
                "modified": now,
                "type": "image",
                "taken": now,
                "private": True,
                "favorite": False,
            }
        )
    lib.state["items"] = items
    lib.state["scanned_at"] = now
    lib.loaded_config_signature = gi._config_signature(gi._load_config_from(lib.config_store))


def test_wiring() -> int:
    """A. The moments router publishes the caller identity (scope_request)."""
    print("\n[A — scope_request wiring on the moments router]")
    failures = 0

    def _dep_name(dep) -> str:
        target = getattr(dep, "dependency", None) or getattr(dep, "call", None)
        return getattr(target, "__name__", "") or getattr(getattr(target, "func", None), "__name__", "")

    calls = [_dep_name(d) for d in m.router.dependencies]
    if not check(
        "moments router mounts path_scope.scope_request",
        "scope_request" in calls,
        f"dependencies={calls}",
    ):
        failures += 1
    return failures


def test_seeded_feed() -> int:
    """B. Seeded library → non-empty stats/timeline/highlights/month."""
    print("\n[B — seeded per-user library feeds]")
    failures = 0
    _seed_library(USER, with_private=True)
    hdr = hdrs(USER)

    r = client.get("/api/moments/stats", headers=hdr)
    body = r.json() if r.status_code == 200 else {}
    if not check(
        "stats: 200 with non-empty total",
        r.status_code == 200 and body.get("total") == 5,
        f"HTTP {r.status_code} {json.dumps(body)[:200]}",
    ):
        failures += 1
    if not check("stats: private item excluded from the feed", body.get("total") == 5, str(body.get("total"))):
        failures += 1

    r = client.get("/api/moments/timeline", params={"per_month": 4}, headers=hdr)
    body = r.json() if r.status_code == 200 else {}
    months = body.get("months", [])
    if not check(
        "timeline: 200 with at least one month bucket",
        r.status_code == 200 and len(months) >= 1 and body.get("total") == 5,
        f"HTTP {r.status_code} {json.dumps(body)[:200]}",
    ):
        failures += 1
    if months and not check(
        "timeline: month rows carry samples",
        all(mo.get("count", 0) >= 1 and mo.get("samples") for mo in months),
        str(months),
    ):
        failures += 1

    r = client.get("/api/moments/highlights", headers=hdr)
    body = r.json() if r.status_code == 200 else {}
    picked = [h["path"] for h in body.get("highlights", [])]
    if not check(
        "highlights: 200 with curated picks, no private item",
        r.status_code == 200 and len(picked) >= 1 and not any(p.endswith("secret.jpg") for p in picked),
        f"HTTP {r.status_code} {json.dumps(body)[:200]}",
    ):
        failures += 1

    if months:
        key = months[0]["month"]
        r = client.get("/api/moments/month", params={"month": key}, headers=hdr)
        body = r.json() if r.status_code == 200 else {}
        if not check(
            f"month({key}): expand returns its items",
            r.status_code == 200 and body.get("count", 0) >= 1 and body.get("items"),
            f"HTTP {r.status_code} {json.dumps(body)[:200]}",
        ):
            failures += 1
    else:
        check(f"month expand (no month to expand)", False, "timeline produced no months")
        failures += 1
    return failures


def test_route_smoke() -> int:
    """E. All six routes answer with a test-user token (#115 TG1)."""
    print("\n[E — all six moments routes smoke]")
    failures = 0
    hdr = hdrs(USER)
    seeded_item = os.path.join(HOME, "photos", "p0.jpg")
    month_key = time.strftime("%Y-%m")  # p0.jpg is dated "now" → this month

    probes = [
        ("library", "/api/moments/library", {}),
        ("timeline", "/api/moments/timeline", {"params": {"per_month": 3}}),
        ("highlights", "/api/moments/highlights", {}),
        ("stats", "/api/moments/stats", {}),
        ("month", "/api/moments/month", {"params": {"month": month_key}}),
        # The path converter keeps the leading slash: "/item/" + "/tmp/…".
        ("item", "/api/moments/item/" + seeded_item, {}),
    ]
    for name, url, kwargs in probes:
        r = client.get(url, headers=hdr, **kwargs)
        if not check(f"{name}: 200 with a test-user token", r.status_code == 200, f"HTTP {r.status_code}"):
            failures += 1

    r = client.get("/api/moments/library", headers=hdr)
    body = r.json() if r.status_code == 200 else {}
    if not check(
        "library: counts the seeded library, no private item",
        r.status_code == 200 and body.get("total") == 5 and body.get("counts"),
        f"HTTP {r.status_code} {json.dumps(body)[:160]}",
    ):
        failures += 1

    r = client.get("/api/moments/item/" + os.path.join(HOME, "photos", "nope.jpg"), headers=hdr)
    if not check("item: unknown path → 404", r.status_code == 404, f"HTTP {r.status_code}"):
        failures += 1
    return failures


def test_isolation_and_auth() -> int:
    """C/D. Another account sees nothing; no JWT → 401."""
    print("\n[C/D — isolation + auth]")
    failures = 0
    _seed_library(OTHER)  # OTHER has its own library — never sees USER's items

    r = client.get("/api/moments/stats", headers=hdrs(USER))
    total_user = r.json().get("total") if r.status_code == 200 else None
    r = client.get("/api/moments/stats", headers=hdrs(OTHER))
    total_other = r.json().get("total") if r.status_code == 200 else None
    if not check(
        "per-user isolation: each account sees only its own library",
        total_user == 5 and total_other == 5,
        f"user={total_user} other={total_other}",
    ):
        failures += 1

    # A third account with no seeded library must see an empty feed (the
    # pre-#255 bug made *every* account see this, regardless of its library).
    r = client.get("/api/moments/stats", headers=hdrs("moments-stranger"))
    body = r.json() if r.status_code == 200 else {}
    if not check(
        "unseeded account: empty feed, not another user's items",
        r.status_code == 200 and body.get("total") == 0,
        f"HTTP {r.status_code} {json.dumps(body)[:200]}",
    ):
        failures += 1

    r = client.get("/api/moments/stats")
    if not check("stats without JWT → 401", r.status_code == 401, f"HTTP {r.status_code}"):
        failures += 1
    return failures


def main() -> int:
    global HOME
    HOME = os.path.join(str(Path(DATA)), "users", USER)  # deterministic home for seeded paths
    failures = 0
    try:
        failures += test_wiring()
        failures += test_seeded_feed()
        failures += test_route_smoke()
        failures += test_isolation_and_auth()
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    print(f"\n{'PASS' if failures == 0 else 'FAIL'} — {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
