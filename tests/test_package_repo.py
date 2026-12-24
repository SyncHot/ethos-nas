#!/usr/bin/env python3
"""Signed repository tests: index signature, manifest hash, tamper rejection."""

import asyncio
import base64
import functools
import hashlib
import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-pkg-repo-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "pkg-repo-test"
os.environ["ETHOS_PACKAGES_ALLOW_INSECURE"] = "1"
os.environ["ETHOS_PACKAGES_ALLOW_PRIVATE"] = "1"
sys.path.insert(0, str(ROOT))

from backend.services import package_repo, packages_store  # noqa: E402
from backend.services.package_schema import PackageError  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main() -> int:
    port = free_port()
    repo = TMP / "repo"
    pkg = repo / "demo"
    pkg.mkdir(parents=True)
    (pkg / "app.txt").write_text("signed payload\n", encoding="utf-8")
    manifest = {
        "schema": 2,
        "id": "demo",
        "name": "Demo",
        "version": "2.0.0",
        "description": "Signed test",
        "icon": "📦",
        "category": "tools",
        "files": [
            {
                "url": f"http://127.0.0.1:{port}/demo/app.txt",
                "sha256": sha(pkg / "app.txt"),
                "path": "app.txt",
            }
        ],
    }
    manifest_path = pkg / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    index = {
        "schema": 2,
        "name": "Signed repo",
        "packages": [
            {
                "id": "demo",
                "name": "Demo",
                "version": "2.0.0",
                "description": "Signed test",
                "icon": "📦",
                "category": "tools",
                "manifest_url": f"http://127.0.0.1:{port}/demo/manifest.json",
                "manifest_sha256": sha(manifest_path),
                "channel": "stable",
            }
        ],
    }
    index_path = repo / "index.json"
    index_path.write_text(json.dumps(index), encoding="utf-8")

    key = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    (repo / "index.json.sig").write_bytes(base64.b64encode(key.sign(index_path.read_bytes())))

    handler = functools.partial(Quiet, directory=str(repo))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        package_repo.add_source(
            f"http://127.0.0.1:{port}/index.json",
            name="Signed",
            public_key=pub_b64,
            trust="pinned",
        )
        catalog = asyncio.run(package_repo.browse())
        check("signed catalog loads", [p["id"] for p in catalog["packages"]] == ["demo"], str(catalog["errors"]))

        entry = catalog["packages"][0]
        fetched = asyncio.run(package_repo.fetch_manifest(entry))
        check("manifest verifies", fetched["id"] == "demo")

        # ── #429: fresh cached index + newer mutable manifest URL ───────────
        old_entry = dict(entry)
        manifest["version"] = "2.0.1"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        index["packages"][0]["version"] = "2.0.1"
        index["packages"][0]["manifest_sha256"] = sha(manifest_path)
        index_path.write_text(json.dumps(index), encoding="utf-8")
        (repo / "index.json.sig").write_bytes(base64.b64encode(key.sign(index_path.read_bytes())))
        check(
            "fresh cache still has the old index before TTL expiry",
            asyncio.run(package_repo.browse())["packages"][0]["version"] == "2.0.0",
        )
        refreshed = asyncio.run(package_repo.fetch_manifest(old_entry))
        check("stale entry refreshes signed index on checksum mismatch", refreshed["version"] == "2.0.1", str(refreshed.get("version")))
        entry = asyncio.run(package_repo.get_catalog_entry("demo"))
        check("refreshed index is cached for follow-up calls", entry["version"] == "2.0.1", str(entry.get("version")))

        # An installed record wins over the catalog manifest for the fields the
        # window needs: a busy port is re-mapped at install time.
        packages_store.add_package(
            {
                "id": "demo",
                "name": "Demo",
                "version": "2.0.0",
                "runtime": "compose",
                "ui": {"mode": "window", "scheme": "http", "port": 3124, "path": "/"},
                "healthcheck": {"scheme": "http", "port": 3124, "path": "/"},
                "port_remap": {"from": 3000, "to": 3124, "reserved": [3124]},
            }
        )
        packages_store.save_cache({})
        row = asyncio.run(package_repo.browse())["packages"][0]
        check(
            "browse row reports the effective (re-mapped) port",
            (row.get("ui") or {}).get("port") == 3124 and (row.get("port_remap") or {}).get("to") == 3124,
            str(row.get("ui")),
        )
        check("browse row reports the runtime", row.get("runtime") == "compose", str(row.get("runtime")))
        packages_store.remove_package("demo")
        packages_store.save_cache({})

        # ── Key rotation (F-20): a new key verifies; the old key is revoked ──
        index_url = f"http://127.0.0.1:{port}/index.json"
        asyncio.run(package_repo.browse())  # populate the cache under the current key
        check("cache holds the source index", index_url in packages_store.load_cache())
        old_key_id = package_repo.list_sources()[0]["key_id"]
        original_sig = (repo / "index.json.sig").read_bytes()
        rotated = Ed25519PrivateKey.generate()
        rotated_pub = base64.b64encode(rotated.public_key().public_bytes_raw()).decode()
        (repo / "index.json.sig").write_bytes(base64.b64encode(rotated.sign(index_path.read_bytes())))
        package_repo.update_source(0, public_key=rotated_pub)
        check("key rotation evicts the cached index", index_url not in packages_store.load_cache())
        new_key_id = package_repo.list_sources()[0]["key_id"]
        check(
            "rotation refreshes key_id", new_key_id and new_key_id != old_key_id and len(new_key_id) == 16, new_key_id
        )
        catalog = asyncio.run(package_repo.browse())
        check(
            "rotated key verifies the index", [p["id"] for p in catalog["packages"]] == ["demo"], str(catalog["errors"])
        )
        # The repository still serves a signature from the old (revoked) key: reject.
        (repo / "index.json.sig").write_bytes(original_sig)
        packages_store.save_cache({})
        catalog = asyncio.run(package_repo.browse(force=True))
        check(
            "revoked key's signature rejected",
            not catalog["packages"] and bool(catalog["errors"]),
            str(catalog["errors"]),
        )
        # Leave the fixture consistent: the pinned key verifies the served index.
        (repo / "index.json.sig").write_bytes(base64.b64encode(rotated.sign(index_path.read_bytes())))
        packages_store.save_cache({})

        # Tamper the index; force a refresh with no cache.
        index_path.write_text(json.dumps({**index, "name": "Tampered"}), encoding="utf-8")
        packages_store.save_cache({})
        catalog = asyncio.run(package_repo.browse(force=True))
        check("tampered index rejected", not catalog["packages"] and bool(catalog["errors"]), str(catalog["errors"]))

        # Tamper the manifest but keep the index hash: fetch_manifest must reject.
        # Restore a properly signed index first so the failure is the checksum.
        index_path.write_text(json.dumps(index), encoding="utf-8")
        (repo / "index.json.sig").write_bytes(base64.b64encode(rotated.sign(index_path.read_bytes())))
        manifest_path.write_text(json.dumps({**manifest, "version": "9.9.9"}), encoding="utf-8")
        try:
            asyncio.run(package_repo.fetch_manifest(entry))
            ok = False
            detail = ""
        except PackageError as exc:
            ok = True
            detail = exc.detail
        check("tampered manifest rejected", ok and "checksum" in detail, detail)
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
