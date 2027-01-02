#!/usr/bin/env python3
"""Tests for signed disaster recovery bundle (issue #671).

Covers export, signature verification, dry-run conflict detection,
secrets exclusion/opt-in and import round-trip.

Run:
    .venv/bin/python tests/test_config_portability.py
"""

import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

# Set up isolated data dir before importing backend config
_DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-bundle-test-"))
os.environ["ETHOS_DATA_DIR"] = str(_DATA_DIR)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config import settings, APP_VERSION  # noqa: E402
from backend.services import config_bundle  # noqa: E402

_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main():
    data = Path(settings.DATA_DIR)
    data.mkdir(parents=True, exist_ok=True)

    # Create sample state files
    (data / "settings.json").write_text(json.dumps({"theme": "dark"}))
    (data / "users.json").write_text(json.dumps({"admin": {"pw": "secret"}}))
    users_dir = data / "users"
    users_dir.mkdir(exist_ok=True)
    alice_dir = users_dir / "alice"
    alice_dir.mkdir(exist_ok=True)
    (alice_dir / "wallpaper.json").write_text(json.dumps({"wallpaper": "dusk"}))
    packages_dir = data / "packages"
    packages_dir.mkdir(exist_ok=True)
    (packages_dir / "installed.json").write_text(json.dumps({"pkgs": []}))

    # Export without secrets
    payload = config_bundle.export_bundle(include_secrets=False)
    check("export produces bytes", bool(payload) and len(payload) > 0)

    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        names = set(zf.namelist())
        manifest_raw = zf.read("manifest.json")
        manifest = json.loads(manifest_raw)

    check("manifest present", "manifest.json" in names)
    check("manifest has no public_key", "public_key" not in manifest and "signature" in manifest)
    check("app_version in manifest", manifest.get("app_version") == APP_VERSION)
    # verify sha256 present for files
    files_ok = all("sha256" in f for f in manifest.get("files", []))
    check("manifest files have sha256", files_ok, f"files={manifest.get('files')}")
    check("secrets excluded by default", "users.json" not in names, f"names={names}")
    check("settings.json included", "settings.json" in names)

    # Signature verification via dry-run
    try:
        dry = config_bundle.import_dry_run(payload)
        sig_ok = dry.get("ok") is True
    except Exception as e:
        sig_ok = False
        dry = {"error": str(e)}
    check("dry-run verifies signature", sig_ok, str(dry.get("error")) if not sig_ok else "")

    # Conflict detection
    # Modify settings.json to cause size difference
    (data / "settings.json").write_text(json.dumps({"theme": "light", "extra": 1}))
    dry2 = config_bundle.import_dry_run(payload)
    conflicts = dry2.get("conflicts", [])
    has_conflict = any(c["file"] == "settings.json" and c["type"] == "exists_diff_size" for c in conflicts)
    check("dry-run reports size conflict", has_conflict, f"conflicts={conflicts}")

    # Import should restore original
    # First revert file to different content to ensure import changes it
    (data / "settings.json").write_text(json.dumps({"theme": "light"}))
    try:
        imp = config_bundle.import_bundle(payload)
        imported_ok = imp.get("ok") is True
    except Exception as e:
        imported_ok = False
        imp = {"error": str(e)}
    check("import succeeds", imported_ok, str(imp.get("error")) if not imported_ok else "")

    restored = json.loads((data / "settings.json").read_text())
    check("settings restored from bundle", restored.get("theme") == "dark", f"restored={restored}")

    # Secrets opt-in
    payload_secret = config_bundle.export_bundle(include_secrets=True)
    with zipfile.ZipFile(io.BytesIO(payload_secret)) as zf:
        names_secret = set(zf.namelist())
    check("secrets included when opt-in", "users.json" in names_secret, f"names={names_secret}")

    # Tamper detection: modify manifest signature -> should fail
    # Create a copy with altered manifest
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        with zipfile.ZipFile(io.BytesIO(payload)) as src:
            for name in src.namelist():
                if name == "manifest.json":
                    # load, modify, keep same signature
                    m = json.loads(src.read(name))
                    m["app_version"] = "0.0.0"
                    zf.writestr(name, json.dumps(m))
                else:
                    zf.writestr(name, src.read(name))
    bad_payload = bad_buf.getvalue()
    try:
        config_bundle.import_dry_run(bad_payload)
        tamper_ok = False
    except config_bundle.BundleError as e:
        tamper_ok = "Signature verification failed" in str(e) or "verification" in str(e).lower()
    check("tampered manifest fails signature verification", tamper_ok)

    # File hash mismatch detection
    bad_buf2 = io.BytesIO()
    with zipfile.ZipFile(bad_buf2, "w") as zf:
        with zipfile.ZipFile(io.BytesIO(payload)) as src:
            for name in src.namelist():
                if name == "settings.json":
                    # change content
                    zf.writestr(name, b'{"theme":"hacked"}')
                else:
                    zf.writestr(name, src.read(name))
    bad_payload2 = bad_buf2.getvalue()
    try:
        config_bundle.import_dry_run(bad_payload2)
        hash_ok = False
    except config_bundle.BundleError as e:
        hash_ok = "Hash mismatch" in str(e)
    check("tampered file content fails hash verification", hash_ok)

    failed = [n for n, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
