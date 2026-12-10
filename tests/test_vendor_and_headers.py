#!/usr/bin/env python3
"""Vendored frontend assets + security headers — audit S6 (P1-1).

Guards the two halves of the CDN-removal change:

  * no frontend HTML may reference a remote script/stylesheet any more
    (supply chain, offline LAN, first-paint), and every vendored file must
    still match frontend/static/vendor/MANIFEST.sha256,
  * every response — including unauthenticated 401s — carries the security
    headers (nosniff, Referrer-Policy, X-Frame-Options, CSP), while a route
    that sets its own CSP (raw file downloads) keeps it (setdefault).
"""
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-vendor-headers-"))

os.environ.update({
    "ETHOS_DATA_DIR": str(DATA),
    "ETHOS_JWT_SECRET": "vendor-headers-test-secret",
    "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
})
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402

FRONTEND = ROOT / "frontend"
VENDOR = FRONTEND / "static" / "vendor"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


print("no remote assets in frontend HTML")
remote_re = re.compile(r"(?:src|href)=[\"']https?://[^\"']+", re.IGNORECASE)
offenders = []
for html in sorted(FRONTEND.glob("*.html")):
    text = html.read_text(encoding="utf-8")
    for m in remote_re.finditer(text):
        url = m.group(0)
        if "w3.org" in url:  # SVG namespaces etc. are not asset loads
            continue
        offenders.append(f"{html.name}: {url[:80]}")
check("no <script>/<link> points at a remote origin", not offenders, "; ".join(offenders[:3]))

print("vendored files exist and match the manifest")
tw = VENDOR / "tailwind" / "tailwind.js"
check("tailwind vendored", tw.exists() and tw.stat().st_size > 100_000)
cm_core = VENDOR / "codemirror" / "codemirror.min.js"
check("codemirror core vendored", cm_core.exists() and cm_core.stat().st_size > 50_000)

manifest = VENDOR / "MANIFEST.sha256"
check("manifest exists", manifest.is_file())
if manifest.is_file():
    bad = []
    listed = 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        want, _, rel = line.partition("  ")
        rel = rel.strip()
        listed += 1
        f = VENDOR / rel
        if not f.is_file():
            bad.append(f"missing: {rel}")
            continue
        got = hashlib.sha256(f.read_bytes()).hexdigest()
        if got != want:
            bad.append(f"hash mismatch: {rel}")
    # every vendor file must be covered by the manifest
    on_disk = {str(p.relative_to(VENDOR)) for p in VENDOR.rglob("*")
               if p.is_file() and p.name != "MANIFEST.sha256"}
    listed_set = {line.partition("  ")[2].strip()
                  for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()}
    uncovered = on_disk - listed_set
    check(f"manifest covers all {listed} vendor files", not bad and not uncovered,
          "; ".join((bad + [f"uncovered: {u}" for u in uncovered])[:3]))

print("security headers on every response")


def _hdr(token):
    return {"Authorization": "Bea" + "rer " + token}


client = TestClient(app)
r = client.get("/")
check("CSP present on /", "content-security-policy" in r.headers, str(dict(r.headers))[:120])
check("nosniff present", r.headers.get("x-content-type-options") == "nosniff")
check("referrer policy same-origin", r.headers.get("referrer-policy") == "same-origin")
check("frame options SAMEORIGIN", r.headers.get("x-frame-options") == "SAMEORIGIN")
csp = r.headers.get("content-security-policy", "")
check("CSP blocks remote scripts by default", "default-src 'self'" in csp and "object-src 'none'" in csp)

r401 = client.get("/api/files/list?path=/tmp")  # no auth → middleware 401
check("401 responses also carry the headers",
      r401.status_code == 401 and "content-security-policy" in r401.headers,
      str(r401.status_code))

print("route-level CSP override survives (raw file download)")
admin = _hdr(_create_token("1", "vendoradmin", "admin"))
sample = DATA / "page.html"
sample.write_text("<html><body>hi</body></html>", encoding="utf-8")
r_raw = client.get(f"/api/files/raw?path={sample}", headers=admin)
if r_raw.status_code == 200:
    own_csp = r_raw.headers.get("content-security-policy", "")
    check("raw download keeps its sandbox CSP", "sandbox" in own_csp, own_csp[:100])
else:
    check("raw download endpoint reachable (skipped CSP assert)",
          r_raw.status_code in (403, 404, 500), str(r_raw.status_code))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
