"""End-to-end test — Public Share Links.

Part A (API, always runs): PAM login → create links for a temp file and folder →
verify public token endpoints work WITHOUT auth (exact bytes, dir listing,
per-file download), traversal is rejected, max_downloads enforcement returns 410,
expiry metadata is sane, and revocation makes the URL 404. Self-cleaning: deletes
its own links and temp tree at the end.

Part B (UI via Playwright, auto-skips when chromium is unavailable): login → open
the Shared Links app → seeded row renders with status chip → creating a link from
the form adds a new row.

Run:  .venv/bin/python tests/test_share_links.py   (server must be up)
      ETHOS_TEST_BASE=http://127.0.0.1:9001 to target a non-default port.
"""

import json
import os
from typing import Any


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


import io
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from fixture_remote import FixtureBackend

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
PASS = _require_test_password()

# Fixtures live where the SERVER can see them: guest-side for the QA VM (#107),
# host /tmp for a local isolated instance.
FX = FixtureBackend.from_env(BASE, USER, PASS)


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def api(method, path, token=None, body=None) -> tuple[int, Any]:
    """Minimal JSON API client. Returns (status_code, parsed_json_or_None)."""
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def http_get(url):
    """Raw GET without auth. Returns (status_code, body_bytes)."""
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def login():
    code, data = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"login failed: HTTP {code}")
    return data["token"]


# ── Part A: API E2E ───────────────────────────────────────────────────────────


def part_a(token) -> int:
    failures = 0
    print("\nPart A — API")

    payload_a = b"ethos-share-probe-A\n" * 64
    payload_b = "hello from shared folder\n".encode()
    tmpdir = FX.scoped_tmpdir(prefix="ethos-shares-", writable=False)
    file_a = os.path.join(tmpdir, "probeA.bin")
    sub = os.path.join(tmpdir, "subfolder")
    file_b = os.path.join(sub, "probeB.txt")
    FX.mkdir_p(sub)
    FX.write_bytes(file_a, payload_a)
    FX.write_bytes(file_b, payload_b)

    created_ids = []
    try:
        # ── 1. Create a file link (no options) ────────────────────────────
        code, link = api("POST", "/api/share-links", token, {"path": file_a})
        if not check("create file link → 200", code == 200 and isinstance(link, dict), f"HTTP {code} {link}"):
            return failures + 1
        created_ids.append(link["id"])
        tok = link["token"]
        pub_url = f"{BASE}/api/share-links/public/{tok}"

        if not check("link has required fields", all(k in link for k in ("id", "path", "name", "token", "created_at"))):
            failures += 1
        if not check("default name is basename", link.get("name") == "probeA.bin", str(link.get("name"))):
            failures += 1
        if not check("response includes url", (link.get("url") or "").endswith(f"/public/{tok}"), str(link.get("url"))):
            failures += 1

        # ── 2. Public download WITHOUT auth returns exact bytes ───────────
        status, body = http_get(pub_url)
        if not check("public file GET (no JWT) → 200", status == 200, f"HTTP {status}"):
            failures += 1
        if not check("downloaded bytes match source", body == payload_a, f"{len(body)} vs {len(payload_a)} bytes"):
            failures += 1

        code, links = api("GET", "/api/share-links", token)
        mine = next((l for l in (links or {}).get("links", []) if l["id"] == link["id"]), None)
        if not check("list shows the new link with status=active", mine and mine.get("status") == "active"):
            failures += 1
        if not check("download counter incremented to 1", mine and mine.get("downloads") == 1, str(mine)):
            failures += 1

        # ── 3. Directory link: listing + per-file download + traversal ────
        code, dlink = api("POST", "/api/share-links", token, {"path": sub, "name": "shared-folder"})
        if not check("create dir link → 200", code == 200 and isinstance(dlink, dict), f"HTTP {code}"):
            failures += 1
            return failures
        created_ids.append(dlink["id"])
        dtok = dlink["token"]

        status, raw = http_get(f"{BASE}/api/share-links/public/{dtok}")
        listing = json.loads(raw.decode()) if status == 200 else {}
        names = [f["name"] for f in listing.get("files", [])]
        if not check(
            "public dir GET → JSON listing",
            status == 200 and listing.get("kind") == "directory" and "probeB.txt" in names,
            raw[:200].decode(errors="replace"),
        ):
            failures += 1

        status, body = http_get(f"{BASE}/api/share-links/public/{dtok}/download?file=probeB.txt")
        if not check("per-file download from shared dir", status == 200 and body == payload_b, f"HTTP {status}"):
            failures += 1

        status, _ = http_get(f"{BASE}/api/share-links/public/{dtok}/download?file=../probeA.bin")
        if not check("traversal ../ rejected (400)", status == 400, f"HTTP {status}"):
            failures += 1
        status, _ = http_get(f"{BASE}/api/share-links/public/{dtok}/download?file=/etc/passwd")
        if not check("absolute path rejected (400)", status == 400, f"HTTP {status}"):
            failures += 1

        # ── 4. max_downloads enforcement → 410 after cap ──────────────────
        code, mlink = api("POST", "/api/share-links", token, {"path": file_a, "max_downloads": 1})
        if not check("create link with max_downloads=1", code == 200 and isinstance(mlink, dict), f"HTTP {code}"):
            failures += 1
            return failures
        created_ids.append(mlink["id"])
        murl = f"{BASE}/api/share-links/public/{mlink['token']}"
        s1, _ = http_get(murl)
        s2, body2 = http_get(murl)
        if not check("first download within cap → 200", s1 == 200, f"HTTP {s1}"):
            failures += 1
        if not check("second download over cap → 410", s2 == 410, f"HTTP {s2} {body2[:120]!r}"):
            failures += 1

        # ── 5. Expiry metadata ────────────────────────────────────────────
        code, elink = api("POST", "/api/share-links", token, {"path": file_a, "expires_in_days": 30})
        if not check("create link with expires_in_days=30", code == 200 and isinstance(elink, dict), f"HTTP {code}"):
            failures += 1
            return failures
        created_ids.append(elink["id"])
        exp = elink.get("expires_at")
        ok_exp = False
        if exp:
            try:
                dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                delta = dt - datetime.now(timezone.utc)
                ok_exp = timedelta(days=29, hours=12) < delta <= timedelta(days=30, hours=1)
            except ValueError:
                pass
        if not check("expires_at ≈ now + 30 days", ok_exp, str(exp)):
            failures += 1

        # ── 6. Validation errors ──────────────────────────────────────────
        code, data = api("POST", "/api/share-links", token, {"path": os.path.join(tmpdir, "does-not-exist")})
        if not check("missing path → 400", code == 400, f"HTTP {code}"):
            failures += 1
        code, data = api("POST", "/api/share-links", token, {"path": file_a, "max_downloads": 0})
        if not check("max_downloads=0 → 422/400", code in (400, 422), f"HTTP {code}"):
            failures += 1

        # ── 7. Revocation ─────────────────────────────────────────────────
        status, _ = http_get(pub_url)
        if not check("link still live before delete", status == 200, f"HTTP {status}"):
            failures += 1
        code, data = api("DELETE", f"/api/share-links/{link['id']}", token)
        if not check("delete link → ok", code == 200 and (data or {}).get("ok"), f"HTTP {code}"):
            failures += 1
        status, _ = http_get(pub_url)
        if not check("revoked URL → 404", status == 404, f"HTTP {status}"):
            failures += 1
        code, data = api("DELETE", "/api/share-links/nonexistent-id-1234567890", token)
        if not check("delete unknown id → 404", code == 404, f"HTTP {code}"):
            failures += 1

    finally:
        for lid in created_ids:
            api("DELETE", f"/api/share-links/{lid}", token)
        FX.rmtree(tmpdir)

    return failures


# ── Part B: UI (Playwright) ──────────────────────────────────────────────────


def part_a2_multi(token) -> int:
    """Multi-file links (Photo Station multi-share): ONE link → gallery page,
    per-file download, thumbnails, and all-as-zip."""
    failures = 0
    print("\nPart A2 — API: multi-file links")

    from PIL import Image

    tmpdir = FX.scoped_tmpdir(prefix="ethos-shares-multi-", writable=False)
    d1 = os.path.join(tmpdir, "trip-a")
    d2 = os.path.join(tmpdir, "trip-b")
    FX.mkdir_p(d1)
    FX.mkdir_p(d2)

    def make_png(path, rgb):
        # Build the PNG in memory and drop it wherever FX can reach (#107).
        buf = io.BytesIO()
        Image.new("RGB", (80, 60), rgb).save(buf, format="PNG")
        FX.write_bytes(path, buf.getvalue())
        return path

    f1 = make_png(os.path.join(d1, "sunset.png"), (255, 120, 0))
    f2 = make_png(os.path.join(d1, "beach.png"), (0, 160, 255))
    # duplicate basename in a different folder → display-name collision
    f3 = make_png(os.path.join(d2, "sunset.png"), (0, 200, 80))

    created_ids = []
    try:
        code, link = api(
            "POST", "/api/share-links", token, {"paths": [f1, f2, f3], "name": "Trip photos", "expires_in_days": 7}
        )
        if not check("create multi link → 200", code == 200 and isinstance(link, dict), f"HTTP {code} {link}"):
            return failures + 1
        created_ids.append(link["id"])
        tok = link["token"]
        murl = f"{BASE}/api/share-links/public/{tok}"

        if not check(
            "multi link stores files list (3, deduped)",
            len(link.get("files", [])) == 3 and link.get("path") == "",
            str(link.get("files")),
        ):
            failures += 1
        if not check("custom label kept", link.get("name") == "Trip photos", str(link.get("name"))):
            failures += 1

        status, raw = http_get(murl)
        page = raw.decode(errors="replace")
        if not check(
            "public multi GET (no JWT) → HTML gallery",
            status == 200 and "<html" in page.lower() and "ITEMS" in page,
            f"HTTP {status} {page[:150]!r}",
        ):
            failures += 1
        for needle in ("sunset.png", "beach.png", "sunset (2).png", "/zip"):
            if not check(f"gallery page references {needle!r}", needle in page):
                failures += 1

        # per-file download by display name (incl. the collision-renamed one)
        status, body = http_get(murl + "/download?file=beach.png")
        if not check("per-file download beach.png", status == 200 and body == FX.read_bytes(f2), f"HTTP {status}"):
            failures += 1
        status, _ = http_get(murl + "/download?file=sunset%20(2).png")
        if not check("collision-renamed file downloadable", status == 200, f"HTTP {status}"):
            failures += 1
        status, _ = http_get(murl + "/download?file=nope.png")
        if not check("unknown file → 404", status == 404, f"HTTP {status}"):
            failures += 1

        # thumbnail: real PNG → WebP bytes (or SVG fallback — both acceptable)
        status, tbytes = http_get(murl + "/thumb?file=beach.png")
        # RIFF prefix covers WebP; SVG placeholder is an acceptable fallback
        ok_thumb = status == 200 and (tbytes[:4] in (b"RIFF", b"<svg") or tbytes.startswith(b"<?xml"))
        if not check("thumbnail → 200 webp/svg", ok_thumb, f"HTTP {status} head={tbytes[:8]!r}"):
            failures += 1

        # zip: valid archive with all three files and exact contents
        status, zbytes = http_get(murl + "/zip")
        if not check("download-all zip → 200", status == 200, f"HTTP {status}"):
            failures += 1
        else:
            import io as _io, zipfile as _zf

            try:
                zf = _zf.ZipFile(_io.BytesIO(zbytes))
                names = set(zf.namelist())
                ok_names = names == {"sunset.png", "beach.png", "sunset (2).png"}
                if not check("zip contains all 3 entries (collision renamed)", ok_names, str(names)):
                    failures += 1
                if not check("zip entry bytes match source", zf.read("sunset (2).png") == FX.read_bytes(f3)):
                    failures += 1
            except Exception as e:
                if not check("zip is a valid archive", False, str(e)):
                    failures += 1

        code, links = api("GET", "/api/share-links", token)
        mine = next((l for l in (links or {}).get("links", []) if l["id"] == link["id"]), None)
        # downloads so far: beach.png + sunset(2) + zip = 3
        if not check("download counter counts per-file + zip", mine and mine.get("downloads") == 3, str(mine)):
            failures += 1

        code, data = api("POST", "/api/share-links", token, {"paths": [f1, os.path.join(tmpdir, "missing.png")]})
        if not check("multi with missing file → 400", code == 400, f"HTTP {code}"):
            failures += 1
        code, data = api("POST", "/api/share-links", token, {"paths": []})
        if not check("empty paths → 422/400", code in (400, 422), f"HTTP {code}"):
            failures += 1
        code, data = api("POST", "/api/share-links", token, {})
        if not check("neither path nor paths → 400", code == 400, f"HTTP {code}"):
            failures += 1

    finally:
        for lid in created_ids:
            api("DELETE", f"/api/share-links/{lid}", token)
        FX.rmtree(tmpdir)

    return failures


def part_c_password(token) -> int:
    """Password protection (#508): 403 without/wrong password, session cookie
    after a timing-safe verify, counter still enforced, no secret in logs."""
    print("\nPart C — password protection (#508)")
    import urllib.request as _ur

    failures = 0
    PW = "correct horse battery staple"
    tmpdir = FX.scoped_tmpdir(prefix="ethos-shares-pw-", writable=False)
    probe = os.path.join(tmpdir, "secret.txt")
    payload_a = b"password protected payload\n"
    FX.write_bytes(probe, payload_a)
    created_ids: list[str] = []
    try:
        code, link = api("POST", "/api/share-links", token, {"path": probe, "password": PW})
        if not check("create with password → 200", code == 200 and isinstance(link, dict), f"HTTP {code} {link}"):
            return failures
        created_ids.append(str(link.get("id")))
        tok = str(link.get("token"))

        # Password min length enforcement
        code, data = api("POST", "/api/share-links", token, {"path": probe, "password": "short"})
        if not check("create with short password → 422", code == 422, f"HTTP {code} {data}"):
            failures += 1

        blob = json.dumps(link)
        if not check(
            "create response: protected flag, no verifier/plaintext leak",
            link.get("password_protected") is True and "pw" not in link and PW not in blob,
            blob[:160],
        ):
            failures += 1

        status, body = http_get(f"{BASE}/api/share-links/public/{tok}")
        try:
            detail = str(json.loads(body.decode()).get("detail", ""))
        except Exception:
            detail = body.decode(errors="replace")
        if not check(
            "public GET without password → 403 (readable, no disk path)",
            status == 403 and "password" in detail.lower() and tmpdir not in detail,
            f"HTTP {status} {detail[:120]!r}",
        ):
            failures += 1

        code, data = api("POST", f"/api/share-links/public/{tok}/verify", None, {"password": "wrong-pass"})
        if not check("verify wrong password → 403", code == 403, f"HTTP {code} {data}"):
            failures += 1

        # Password min length enforcement on verify
        code, data = api("POST", f"/api/share-links/public/{tok}/verify", None, {"password": "short"})
        if not check("verify with short password → 422", code == 422, f"HTTP {code} {data}"):
            failures += 1

        # Rate limit: after several failed attempts, verify returns 429
        for i in range(4):
            code, data = api("POST", f"/api/share-links/public/{tok}/verify", None, {"password": "wrong-pass"})
            if not check(f"verify wrong password #{i + 2} → 403", code == 403, f"HTTP {code} {data}"):
                failures += 1
        code, data = api("POST", f"/api/share-links/public/{tok}/verify", None, {"password": "wrong-pass"})
        if not check("verify rate limited → 429", code == 429, f"HTTP {code} {data}"):
            failures += 1

        req = _ur.Request(
            f"{BASE}/api/share-links/public/{tok}/verify",
            data=json.dumps({"password": PW}).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        cookie = ""
        try:
            with _ur.urlopen(req, timeout=30) as resp:
                vcode, vbody = resp.status, json.loads(resp.read().decode())
                for sc in resp.headers.get_all("Set-Cookie") or []:
                    if sc.startswith("sl_auth_"):
                        cookie = sc.split(";")[0]
        except urllib.error.HTTPError as e:
            vcode, vbody = e.code, None
        if not check(
            "verify correct password → 200 + session cookie",
            vcode == 200 and (vbody or {}).get("ok") and bool(cookie),
            f"HTTP {vcode} cookie={cookie[:24]!r}",
        ):
            failures += 1
        else:
            req = _ur.Request(f"{BASE}/api/share-links/public/{tok}")
            req.add_header("Cookie", cookie)
            with _ur.urlopen(req, timeout=30) as resp:
                status, body = resp.status, resp.read()
            if not check(
                "public GET with session → 200 + exact bytes", status == 200 and body == payload_a, f"HTTP {status}"
            ):
                failures += 1

        # Tampered signature must be rejected (HMAC-bound session).
        req = _ur.Request(f"{BASE}/api/share-links/public/{tok}")
        req.add_header("Cookie", f"sl_auth_{str(link.get('id'))[:16]}.9999999999.deadbeef")
        try:
            with _ur.urlopen(req, timeout=30) as resp:
                tstatus = resp.status
        except urllib.error.HTTPError as e:
            tstatus = e.code
        if not check("tampered session cookie → 403", tstatus == 403, f"HTTP {tstatus}"):
            failures += 1

        code, mine = api("GET", "/api/share-links", token)
        row = next((l for l in (mine or {}).get("links", []) if l.get("id") == link.get("id")), None)
        if not check(
            "download counter enforced on protected link (1 after session GET)",
            bool(row) and row.get("downloads") == 1 and row.get("password_protected") is True,
            str(row)[:160],
        ):
            failures += 1

        # Directory link with password: JSON 403 without a session.
        code, dlink = api("POST", "/api/share-links", token, {"path": tmpdir, "password": PW})
        if code == 200 and isinstance(dlink, dict):
            created_ids.append(str(dlink.get("id")))
            status, body = http_get(f"{BASE}/api/share-links/public/{dlink.get('token')}")
            if not check("protected dir listing → 403", status == 403, f"HTTP {status}"):
                failures += 1
        else:
            if not check("create protected dir link → 200", False, f"HTTP {code} {dlink}"):
                failures += 1

        # No plaintext secret in the event log (admin-only endpoint; skipped
        # for non-admin accounts).
        code, logs = api("GET", "/api/logs?limit=200", token)
        if code == 200:
            dump = json.dumps(logs)
            if not check("no plaintext password in /api/logs", PW not in dump and "wrong-pass" not in dump):
                failures += 1
        else:
            print(f"  [SKIP] log audit needs admin (HTTP {code})")
    finally:
        for lid in created_ids:
            api("DELETE", f"/api/share-links/{lid}", token)
        FX.rmtree(tmpdir)
    return failures


def part_b(token) -> int:
    print("\nPart B — UI (Playwright)")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [SKIP] playwright not installed")
        return 0

    failures = 0
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            print(f"  [SKIP] chromium unavailable ({str(e).splitlines()[0][:120]}…)")
            return 0

        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        js_errors: list[str] = []
        page.on("pageerror", lambda e: js_errors.append(str(e)))

        # Seed one link so the table is deterministic.
        tmpdir = FX.scoped_tmpdir(prefix="ethos-shares-ui-", writable=False)
        probe = os.path.join(tmpdir, "uiprobe.txt")
        FX.write_bytes(probe, b"ui share probe\n")
        code, seed = api("POST", "/api/share-links", token, {"path": probe})
        seeded_id = str(seed.get("id")) if isinstance(seed, dict) and seed.get("id") is not None else ""
        # Second seed: password-protected link → the list must badge it (#508).
        code, seed_pw = api("POST", "/api/share-links", token, {"path": probe, "password": "ui-seed-pw"})
        seeded_pw_id = str(seed_pw.get("id")) if isinstance(seed_pw, dict) and seed_pw.get("id") is not None else ""

        try:
            page.goto(BASE, wait_until="networkidle")
            overlay = page.locator("#loginOverlay")
            if overlay.count() and overlay.is_visible():
                page.fill('[data-testid="login-username"]', USER)
                page.fill('[data-testid="login-password"]', PASS)
                page.click('[data-testid="login-submit"]')

            # Wait for the login overlay to hide AND the shell to boot before
            # opening the app — a fixed 2.5 s sleep was not enough on a slow VM
            # and openApp fired while the session was still unauthenticated (#107).
            try:
                from ui_wait import wait_for_js

                wait_for_js(
                    page,
                    "() => { const o = document.getElementById('loginOverlay');"
                    " return !o || o.style.display === 'none'; }",
                    timeout=20_000,
                )
                wait_for_js(page, "() => typeof openApp === 'function'", timeout=20_000)
            except Exception:
                pass

            # Open the Shared Links app directly.
            page.evaluate("openApp('shared-links')")
            row = page.locator(f'[data-testid="sl-row-{seeded_id}"]')
            try:
                row.wait_for(state="visible", timeout=10_000)
                check("seeded link row renders", True)
            except Exception as e:
                if not check("seeded link row renders", False, str(e)[:150]):
                    failures += 1

            # The status chip is a .ui-tag inside the row (the old .sl-chip
            # class no longer exists in share-links.js).
            chip = page.locator(f'[data-testid="sl-row-{seeded_id}"] .ui-tag')
            if not check(
                "status chip shows Active",
                chip.count() > 0 and "Active" in (chip.inner_text() or ""),
                chip.inner_text() if chip.count() else "no chip",
            ):
                failures += 1

            # #508: optional password field at creation + protected badge.
            if not check(
                "create form offers a password field",
                page.locator('[data-testid="sl-new-password"]').count() > 0,
            ):
                failures += 1
            try:
                row_pw = page.locator(f'[data-testid="sl-row-{seeded_pw_id}"]')
                row_pw.wait_for(state="visible", timeout=10_000)
                row_text = row_pw.inner_text() or ""
                if not check("protected link badged in list", "Protected" in row_text, row_text[:160]):
                    failures += 1
            except Exception as e:
                if not check("protected link badged in list", False, str(e)[:150]):
                    failures += 1

            # Create a second link from the form.
            page.fill('[data-testid="sl-new-path"]', probe)
            page.click('[data-testid="sl-create-btn"]')
            try:
                page.wait_for_selector(
                    '[data-testid^="sl-row-"]:not([data-testid="sl-row-' + seeded_id + '"])', timeout=10_000
                )
                check("form create adds a new row", True)
            except Exception as e:
                if not check("form create adds a new row", False, str(e)[:150]):
                    failures += 1

            real_js_errors = [e for e in js_errors if "files/events" not in e]
            if not check("no page JS errors", not real_js_errors, "; ".join(real_js_errors)[:300]):
                failures += 1
        finally:
            # Clean up every link this test created.
            code, data = api("GET", "/api/share-links", token)
            for l in (data or {}).get("links", []):
                if l.get("path", "").startswith(tmpdir):
                    api("DELETE", f"/api/share-links/{l['id']}", token)
            FX.rmtree(tmpdir)
            browser.close()

    return failures


def part_a0_authz() -> int:
    """In-process authz regression (audit #66 F-authz, issue #278).

    Runs the real app with a temp data dir and minted JWTs (pattern:
    tests/test_authz_gaps.py) so both accounts are covered without a second
    PAM account on the server: a non-admin must only see/revoke its own
    links, an admin sees all, and legacy links without `owner` are
    admin-only.
    """
    import shutil
    import tempfile

    data = tempfile.mkdtemp(prefix="ethos-sharelinks-authz-")
    os.environ.update(
        {
            "ETHOS_DATA_DIR": data,
            "ETHOS_JWT_SECRET": "share-links-authz-test-secret",
            "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        }
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from fastapi.testclient import TestClient

    from backend.routers.auth import _create_token
    from backend.services import share_links_service as svc
    from backend.main import app

    failures = 0
    print("Share-link authz (in-process, #278)")
    admin_hdrs = {"Authorization": "Bearer " + _create_token("1", "sl-admin", "admin")}
    user_hdrs = {"Authorization": "Bearer " + _create_token("2", "sl-user", "user")}

    # Fixture files inside the temp data dir (service create_link requires an
    # existing path; ownership is set explicitly, no PAM involved).
    f_user = os.path.join(data, "user-file.txt")
    f_admin = os.path.join(data, "admin-file.txt")
    f_legacy = os.path.join(data, "legacy-file.txt")
    for p in (f_user, f_admin, f_legacy):
        with open(p, "w") as fh:
            fh.write("x")

    l_user = svc.create_link(f_user, name="user-link", owner="sl-user", owner_role="user")
    l_admin = svc.create_link(f_admin, name="admin-link", owner="sl-admin", owner_role="admin")
    l_legacy = svc.create_link(f_legacy, name="legacy-link")  # no owner → admin-only

    client = TestClient(app)

    r = client.get("/api/share-links", headers=user_hdrs)
    code, data_body = r.status_code, r.json()
    ids = {l["id"] for l in (data_body or {}).get("links", [])}
    if not check("non-admin GET sees only own links", ids == {l_user["id"]}, f"HTTP {code} ids={ids}"):
        failures += 1

    r = client.get("/api/share-links", headers=admin_hdrs)
    code, data_body = r.status_code, r.json()
    ids = {l["id"] for l in (data_body or {}).get("links", [])}
    if not check("admin GET sees all links", {l_user["id"], l_admin["id"], l_legacy["id"]} <= ids, f"HTTP {code}"):
        failures += 1

    code = client.delete(f"/api/share-links/{l_admin['id']}", headers=user_hdrs).status_code
    if not check("non-admin DELETE foreign link → 403", code == 403, f"HTTP {code}"):
        failures += 1
    code = client.delete(f"/api/share-links/{l_legacy['id']}", headers=user_hdrs).status_code
    if not check("non-admin DELETE legacy (no owner) link → 403", code == 403, f"HTTP {code}"):
        failures += 1
    code = client.delete(f"/api/share-links/{l_user['id']}", headers=user_hdrs).status_code
    if not check("owner DELETE own link → 200", code == 200, f"HTTP {code}"):
        failures += 1
    code = client.delete(f"/api/share-links/{l_legacy['id']}", headers=admin_hdrs).status_code
    if not check("admin DELETE legacy link → 200", code == 200, f"HTTP {code}"):
        failures += 1
    # Foreign link must survive the rejected deletes.
    r = client.get("/api/share-links", headers=admin_hdrs)
    ids = {l["id"] for l in r.json().get("links", [])}
    if not check(
        "foreign + legacy links survive rejected deletes",
        l_admin["id"] in ids and l_legacy["id"] not in ids,
        f"ids={ids}",
    ):
        failures += 1

    client.close()
    shutil.rmtree(data, ignore_errors=True)
    return failures


def main() -> int:
    print(f"Public Share Links E2E — {BASE}")

    total = part_a0_authz()
    token = login()

    total = part_a(token)
    total += part_a2_multi(token)
    total += part_c_password(token)
    total += part_b(token)

    print(f"\n{'=' * 50}\nRESULT: {'PASS' if total == 0 else f'{total} FAILURE(S)'}")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
