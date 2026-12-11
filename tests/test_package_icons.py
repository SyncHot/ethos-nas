#!/usr/bin/env python3
"""Tests — package icon proxy (strict CSP regression, v2.56.3+).

The security-headers change ships ``img-src 'self'``, which blocks the
raw.githubusercontent.com icons community packages declare. The core now
proxies those through ``GET /api/packages/icon`` and rewrites every
``icon_url`` it emits. This test covers:

  • ``package_icons.icon_proxy_url`` allow-listing (host, scheme, extension)
  • ``fetch_icon`` caching + content types + refusals
  • the endpoint's auth gate, response headers and error shape
  • API responses exposing proxied URLs only (desktop-icons, installed list)

Run: .venv/bin/python tests/test_package_icons.py
"""

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-package-icons-"))
SECRET = "package-icons-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from backend.services import package_icons, packages_store  # noqa: E402
from backend.services.package_repo import PackageError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


GH_SVG = "https://raw.githubusercontent.com/SyncHot/ethos-packages/main/aurral/icon.svg"
GH_PNG = "https://raw.githubusercontent.com/SyncHot/ethos-packages/main/backup-manager/icon.png"

# ── icon_proxy_url allow-listing ────────────────────────────────────────────

print("icon_proxy_url:")
check("https github raw svg → proxy", package_icons.icon_proxy_url(GH_SVG).startswith("/api/packages/icon?url=https"))
check("https github raw png → proxy", package_icons.icon_proxy_url(GH_PNG).startswith("/api/packages/icon?url="))
check("http refused", package_icons.icon_proxy_url(GH_SVG.replace("https://", "http://")) == "")
check("other host refused", package_icons.icon_proxy_url("https://evil.example.com/x/icon.svg") == "")
check(
    "github.com blob host refused",
    package_icons.icon_proxy_url("https://github.com/SyncHot/ethos-packages/raw/main/x/icon.svg") == "",
)
check(
    "non-image extension refused",
    package_icons.icon_proxy_url("https://raw.githubusercontent.com/a/b/main/evil.js") == "",
)
check("file scheme refused", package_icons.icon_proxy_url("file:///etc/passwd") == "")
check("overlong URL refused", package_icons.icon_proxy_url(GH_SVG + "?pad=" + "x" * 600) == "")
check("empty refused", package_icons.icon_proxy_url("") == "" and package_icons.icon_proxy_url(None) == "")

# ── fetch_icon: cache, content type, refusals ───────────────────────────────

print("fetch_icon:")
calls = []
_real_get_bytes = package_icons.get_bytes


def _fake_get_bytes(url, max_bytes, **kw):
    calls.append(url)
    if url == GH_SVG:
        return b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    if url == GH_PNG:
        return b"\x89PNG fake"
    raise PackageError(f"Repository request failed (HTTP 404)", 404)


package_icons.get_bytes = _fake_get_bytes
try:
    data, ctype = package_icons.fetch_icon(GH_SVG)
    check("svg fetched + content type", data.startswith(b"<svg") and ctype == "image/svg+xml")
    check("cache file written", any((DATA_DIR / "cache" / "package-icons").glob("*.svg")))
    n_before = len(calls)
    data2, _ = package_icons.fetch_icon(GH_SVG)
    check("second fetch served from cache", len(calls) == n_before and data2 == data)

    _, ctype_png = package_icons.fetch_icon(GH_PNG)
    check("png content type", ctype_png == "image/png")

    for bad, why in [
        ("http://raw.githubusercontent.com/a/b/main/icon.svg", "http"),
        ("https://evil.example.com/icon.svg", "host"),
        ("https://raw.githubusercontent.com/a/b/main/x.exe", "extension"),
        ("", "empty"),
    ]:
        try:
            package_icons.fetch_icon(bad)
            check(f"refused ({why})", False, "no error raised")
        except PackageError as exc:
            check(f"refused ({why})", exc.status == 400)
finally:
    package_icons.get_bytes = _real_get_bytes

# ── endpoint + API rewrites (TestClient) ────────────────────────────────────

print("API:")
from backend.main import app  # noqa: E402

client = TestClient(app)


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = (
        base64.urlsafe_b64encode(
            __import__("hmac")
            .new(SECRET.encode(), f"{header}.{payload}".encode(), __import__("hashlib").sha256)
            .digest()
        )
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.{sig}"


headers = {"Authorization": f"Bearer {_token('admin', 'icontest')}"}

r = client.get(f"/api/packages/icon?url={GH_SVG}")
check("icon endpoint requires auth", r.status_code == 401)

r = client.get("/api/packages/icon", headers=headers)
check("missing url → 400", r.status_code == 400)

r = client.get("/api/packages/icon?url=https%3A%2F%2Fevil.example.com%2Fx.svg", headers=headers)
check("disallowed host → 400", r.status_code == 400)

package_icons.get_bytes = _fake_get_bytes
try:
    r = client.get(f"/api/packages/icon?url={GH_SVG}", headers=headers)
    check("allowed icon → 200 svg", r.status_code == 200 and r.headers["content-type"] == "image/svg+xml")
    check("cache-control set", "max-age=" in r.headers.get("cache-control", ""))

    # Seed an installed package with a remote icon; both endpoints must emit
    # the proxied URL, never the raw github one.
    packages_store._INSTALLED.save(
        {
            "items": [
                {
                    "id": "icontest-pkg",
                    "name": "Icon Test",
                    "version": "1.0.0",
                    "icon": "📦",
                    "icon_url": GH_SVG,
                    "ui": {"entry": "index.html"},
                }
            ]
        }
    )

    r = client.get("/api/packages/desktop-icons")
    icons = r.json()
    entry = next((p for p in icons if p["id"] == "icontest-pkg"), None)
    check(
        "desktop-icons exposes proxied url",
        entry is not None and entry["icon_url"].startswith("/api/packages/icon?url="),
    )

    r = client.get("/api/packages", headers=headers)
    rec = next((p for p in r.json()["packages"] if p["id"] == "icontest-pkg"), None)
    check(
        "installed list exposes proxied url", rec is not None and rec["icon_url"].startswith("/api/packages/icon?url=")
    )

    # The single-package record feeds setPackageIdentity() (window header +
    # taskbar icon) — it must expose the proxy URL too, never the raw one.
    r = client.get("/api/packages/icontest-pkg", headers=headers)
    check(
        "package detail exposes proxied url",
        r.status_code == 200 and r.json().get("icon_url", "").startswith("/api/packages/icon?url="),
        str(r.json())[:120],
    )
finally:
    package_icons.get_bytes = _real_get_bytes

# ── summary ─────────────────────────────────────────────────────────────────

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
if failed:
    print("FAILED:", ", ".join(failed))
    sys.exit(1)
print("ALL PASS")
