#!/usr/bin/env python3
"""Photos album public share links (issue #5).

Verifies that a Photos album can be shared as a tokenised public URL for
recipients without an EthOS account: the gallery page, thumbnails, downloads
and .zip all serve only the album's PUBLIC items — private and encrypted
items are excluded live (a later "make private" pull removes them from an
existing link), the share dies with the album, and another account cannot
link someone else's album.

Run: .venv/bin/python tests/test_share_links_albums.py
"""

import base64
import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-album-link-data-"))
SHARE_ROOT = Path(tempfile.mkdtemp(prefix="ethos-album-link-root-"))
SECRET = "album-link-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import gallery  # noqa: E402
from backend.services import path_scope, users_store  # noqa: E402

ALICE = "ethostestalice"
BOB = "ethostestbob"
ALBUM = "alb-link-1"


def _png_bytes() -> bytes:
    """A small valid RGB PNG (thumbnails must encode it to WebP)."""
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 144, 255)).save(buf, "PNG")
    return buf.getvalue()


PNG = _png_bytes()

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(json.dumps({
        "sub": username, "username": username, "role": "user",
        "exp": int(time.time()) + 3600, "iat": int(time.time()),
    }).encode())
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(),
                                hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _record(username: str) -> dict:
    return {
        "id": username, "username": username, "role": "user", "status": "active",
        "created_at": "2026-01-01T00:00:00Z", "last_login": None,
        "source": "test", "api_key": "",
    }


def main() -> int:
    folder = SHARE_ROOT / ALICE / "photos" / "trip"
    folder.mkdir(parents=True)
    public_photo = folder / "public.png"
    photo2 = folder / "photo2.png"
    private_photo = folder / "private.png"
    encrypted = folder / "gone.png.ethos.enc"
    for p in (public_photo, photo2):
        p.write_bytes(PNG)
    private_photo.write_bytes(PNG)
    encrypted.write_bytes(b"ciphertext")

    path_scope.SHARE_ROOTS = (str(SHARE_ROOT),)
    path_scope.home_dir = lambda name: str(SHARE_ROOT / name)
    users_store.save([_record(ALICE), _record(BOB)])

    def item(path: Path, private: bool = False) -> dict:
        return {
            "path": str(path), "name": path.name, "folder": str(folder),
            "size": path.stat().st_size, "modified": path.stat().st_mtime,
            "type": "image", "taken": None, "private": private,
            "favorite": False, "camera": "TestCam",
        }

    # Seed Alice's gallery exactly as a completed scan would have left it.
    lib = gallery._library(ALICE)
    lib.state["items"] = [
        item(public_photo),
        item(photo2),
        item(private_photo, private=True),
        item(encrypted, private=True),
    ]
    lib.albums_store.save([{
        "id": ALBUM, "name": "Trip", "created": time.time(),
        "paths": [str(public_photo), str(private_photo), str(encrypted)],
    }])

    client = TestClient(app, raise_server_exceptions=False)
    alice = {"Authorization": f"Bearer {_token(ALICE)}"}
    bob = {"Authorization": f"Bearer {_token(BOB)}"}
    link_id = None

    try:
        # ── Creation ─────────────────────────────────────────────────────────
        response = client.post("/api/share-links", headers=alice,
                               json={"album_id": ALBUM})
        body = response.json() or {}
        check("owner creates an album link", response.status_code == 200
              and body.get("kind") == "album", str(response.status_code))
        link_id = body.get("id")
        token = body.get("token") or ""
        pub = f"/api/share-links/public/{token}"

        response = client.post("/api/share-links", headers=alice,
                               json={"album_id": "does-not-exist"})
        check("unknown album → 404", response.status_code == 404,
              str(response.status_code))

        response = client.post("/api/share-links", headers=bob,
                               json={"album_id": ALBUM})
        check("another account cannot link someone else's album",
              response.status_code == 404, str(response.status_code))

        response = client.get("/api/share-links", headers=alice)
        listed = [x for x in (response.json() or {}).get("links", [])
                  if x.get("id") == link_id]
        check("album link appears in the list with kind=album",
              len(listed) == 1 and listed[0].get("kind") == "album", str(listed))

        # ── Public serving without any auth ──────────────────────────────────
        response = client.get(pub)
        page = response.text or ""
        check("public album page (no JWT) → 200 HTML",
              response.status_code == 200 and "public.png" in page,
              str(response.status_code))
        check("private and encrypted items never appear",
              "private.png" not in page and "gone.png.ethos.enc" not in page)

        quoted = urllib.parse.quote("public.png")
        response = client.get(f"{pub}/thumb?file={quoted}")
        check("public thumbnail → 200 webp",
              response.status_code == 200
              and response.headers.get("content-type") == "image/webp",
              str(response.status_code))

        response = client.get(f"{pub}/download?file={quoted}")
        check("public download returns the exact bytes",
              response.status_code == 200 and response.content == PNG,
              str(response.status_code))

        response = client.get(f"{pub}/download?file=private.png")
        check("private item is not downloadable", response.status_code == 404,
              str(response.status_code))

        response = client.get(f"{pub}/zip")
        names = zipfile.ZipFile(io.BytesIO(response.content)).namelist() \
            if response.status_code == 200 else []
        check("zip contains only public items",
              response.status_code == 200 and names == ["public.png"], str(names))

        # ── Live resolution: the share follows the album ─────────────────────
        albums = lib.albums_store.load()
        albums[0]["paths"] = sorted(set(albums[0]["paths"]) | {str(photo2)})
        lib.albums_store.save(albums)
        response = client.get(pub)
        check("items added to the album show up live",
              response.status_code == 200 and "photo2.png" in response.text,
              str(response.status_code))

        for it in lib.state["items"]:
            if it["path"] == str(public_photo):
                it["private"] = True
        response = client.get(f"{pub}/download?file={quoted}")
        check("making an item private pulls it from the live share",
              response.status_code == 404, str(response.status_code))
        response = client.get(pub)
        check("the page still serves the remaining public items",
              response.status_code == 200 and "photo2.png" in response.text
              and "public.png" not in response.text, str(response.status_code))

        # ── Death and revocation ─────────────────────────────────────────────
        client.delete(f"/api/gallery/albums/{ALBUM}", headers=alice)
        response = client.get(pub)
        check("deleting the album kills the link (410)",
              response.status_code == 410, str(response.status_code))

        # Recreate an album so revocation can be tested on a live link.
        lib.albums_store.save([{
            "id": ALBUM, "name": "Trip", "created": time.time(),
            "paths": [str(photo2)],
        }])
        response = client.delete(f"/api/share-links/{link_id}", headers=alice)
        check("owner revokes the link", response.status_code == 200,
              str(response.status_code))
        response = client.get(pub)
        check("revoked link → 404", response.status_code == 404,
              str(response.status_code))
    finally:
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        shutil.rmtree(SHARE_ROOT, ignore_errors=True)

    print()
    failed = [name for name, ok, _ in results if not ok]
    if failed:
        print(f"{len(failed)} album share link check(s) failed")
        return 1
    print(f"All {len(results)} album share link checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())