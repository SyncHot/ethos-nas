#!/usr/bin/env python3
"""ethos-pack CLI: build, sign, verify and tamper detection."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "scripts" / "ethos-pack"
TMP = Path(tempfile.mkdtemp(prefix="ethos-pack-test-"))
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def run(*args):
    return subprocess.run([sys.executable, str(PACK), *args], capture_output=True, text=True)


def main() -> int:
    try:
        repo = TMP / "repo"
        pkg = repo / "demo-pkg"
        pkg.mkdir(parents=True)
        (pkg / "docker-compose.yml").write_text("services:\n  app:\n    image: nginx:1.27\n", encoding="utf-8")
        (pkg / "manifest.json").write_text(
            json.dumps(
                {
                    "id": "demo-pkg",
                    "name": "Demo",
                    "version": "1.0.0",
                    "description": "Demo package",
                    "icon": "📦",
                    "category": "tools",
                    "author": "Test",
                    "compose": "docker-compose.yml",
                    "changelog": "1.0.0: initial release",
                }
            ),
            encoding="utf-8",
        )

        keygen = run("keygen", "--out-dir", str(TMP / "keys"))
        check("keygen", keygen.returncode == 0 and (TMP / "keys/repo.key").exists(), keygen.stderr)

        build = run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        check("build", build.returncode == 0, build.stderr)
        index = json.loads((repo / "index.json").read_text())
        entry = index["packages"][0]
        check("index has manifest hash", len(entry.get("manifest_sha256", "")) == 64)
        check(
            "index carries the manifest changelog",
            "1.0.0:" in str(entry.get("changelog")),
            repr(entry.get("changelog")),
        )
        manifest = json.loads((repo / "demo-pkg/manifest.json").read_text())
        check("manifest has compose hash", len(manifest.get("compose", {}).get("sha256", "")) == 64)

        sign = run("sign", "--repo", str(repo), "--key", str(TMP / "keys/repo.key"))
        check("sign", sign.returncode == 0 and (repo / "index.json.sig").exists(), sign.stderr)

        verify = run("verify", "--repo", str(repo), "--pub", str(TMP / "keys/repo.pub"))
        check("verify", verify.returncode == 0, verify.stderr)

        # ── rotate: new key re-signs; the old public half no longer verifies ──
        rotate = run("rotate", "--repo", str(repo), "--key-dir", str(TMP / "keys2"))
        check(
            "rotate writes a new key and re-signs",
            rotate.returncode == 0 and (TMP / "keys2/repo.key").exists(),
            rotate.stderr,
        )
        check(
            "rotate prints the public half and key_id",
            "key_id" in rotate.stdout and "base64" in rotate.stdout,
            rotate.stdout,
        )
        verify_rotated = run("verify", "--repo", str(repo), "--pub", str(TMP / "keys2/repo.pub"))
        check("rotated index verifies with the new key", verify_rotated.returncode == 0, verify_rotated.stderr)
        verify_old = run("verify", "--repo", str(repo), "--pub", str(TMP / "keys/repo.pub"))
        check("old key no longer verifies after rotation", verify_old.returncode != 0)
        check(
            "rotate refreshes the repo's public half",
            (repo / "repo.pub").read_bytes() == (TMP / "keys2/repo.pub").read_bytes(),
        )
        rotate_again = run("rotate", "--repo", str(repo), "--key-dir", str(TMP / "keys2"))
        check("rotate refuses to overwrite an existing key", rotate_again.returncode != 0, rotate_again.stderr)

        # ── lint / readme ───────────────────────────────────────────────────
        (repo / "README.md").write_text("# Demo\n\n<!-- catalog:start -->\n<!-- catalog:end -->\n", encoding="utf-8")
        readme = run("readme", "--repo", str(repo))
        table = (repo / "README.md").read_text(encoding="utf-8")
        check(
            "readme writes the catalog table",
            readme.returncode == 0 and "`demo-pkg`" in table and "1.0.0" in table,
            readme.stderr,
        )

        dirty = run("lint", "--repo", str(repo))
        check(
            "lint rejects a missing min_ethos_version and restart policy",
            dirty.returncode != 0 and "min_ethos_version" in dirty.stderr,
            dirty.stderr,
        )

        (pkg / "manifest.json").write_text(
            json.dumps(
                {
                    "id": "demo-pkg",
                    "name": "Demo",
                    "version": "1.0.0",
                    "description": "Demo package",
                    "icon": "📦",
                    "category": "tools",
                    "author": "Test",
                    "min_ethos_version": "2.0.0",
                    "compose": "docker-compose.yml",
                    "changelog": "1.0.0: initial release",
                }
            ),
            encoding="utf-8",
        )
        (pkg / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n"
            '    healthcheck:\n      test: ["CMD", "true"]\n',
            encoding="utf-8",
        )
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        clean = run("lint", "--repo", str(repo))
        check("lint passes a pinned, restarted service", clean.returncode == 0, clean.stderr)
        check("lint warns about a missing memory limit", "no memory limit" in clean.stdout, clean.stdout)

        (pkg / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n"
            "    mem_limit: 256m\n    cpus: 0.5\n    pids_limit: 128\n"
            '    logging:\n      driver: json-file\n      options:\n        max-size: "10m"\n        max-file: "3"\n'
            '    healthcheck:\n      test: ["CMD", "true"]\n',
            encoding="utf-8",
        )
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        bounded = run("lint", "--repo", str(repo))
        check(
            "lint accepts a bounded service",
            bounded.returncode == 0 and "no memory limit" not in bounded.stdout,
            bounded.stdout,
        )

        # ── changelog per version (ethos-packages#226) ─────────────────────
        clean_manifest = {
            "id": "demo-pkg",
            "name": "Demo",
            "version": "1.0.0",
            "description": "Demo package",
            "icon": "📦",
            "category": "tools",
            "author": "Test",
            "min_ethos_version": "2.0.0",
            "compose": "docker-compose.yml",
            "changelog": "1.0.0: initial release",
        }
        (pkg / "manifest.json").write_text(json.dumps(clean_manifest), encoding="utf-8")
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")

        no_changelog = {k: v for k, v in clean_manifest.items() if k != "changelog"}
        (pkg / "manifest.json").write_text(json.dumps(no_changelog), encoding="utf-8")
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        missing_cl = run("lint", "--repo", str(repo))
        check(
            "lint rejects a package without a changelog",
            missing_cl.returncode != 0 and "changelog is required" in missing_cl.stderr,
            missing_cl.stderr,
        )

        stale_cl = dict(clean_manifest, changelog="0.9.0: previous release")
        (pkg / "manifest.json").write_text(json.dumps(stale_cl), encoding="utf-8")
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        stale = run("lint", "--repo", str(repo))
        check(
            "lint rejects a changelog without the current version",
            stale.returncode != 0 and "no entry for the current version" in stale.stderr,
            stale.stderr,
        )

        (pkg / "manifest.json").write_text(
            json.dumps(dict(clean_manifest, changelog=["1.0.0: alpha", "1.0.0: beta"])),
            encoding="utf-8",
        )
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        index = json.loads((repo / "index.json").read_text())
        entry = index["packages"][0]
        check(
            "index normalizes a list changelog to a string",
            isinstance(entry.get("changelog"), str) and "1.0.0: alpha" in entry["changelog"],
            repr(entry.get("changelog")),
        )

        (pkg / "manifest.json").write_text(json.dumps(clean_manifest), encoding="utf-8")
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")

        (pkg / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: nginx:latest\n    restart: unless-stopped\n", encoding="utf-8"
        )
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        floating = run("lint", "--repo", str(repo))
        check(
            "lint rejects a floating image tag",
            floating.returncode != 0 and "not pinned" in floating.stderr,
            floating.stderr,
        )

        # Restore the tamper fixture: build recomputes compose hashes, so write
        # an untouched compose file and re-sign before the tamper check below.
        (pkg / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n", encoding="utf-8"
        )
        run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        run("sign", "--repo", str(repo), "--key", str(TMP / "keys/repo.key"))

        (repo / "demo-pkg/docker-compose.yml").write_text("services:\n  app:\n    image: evil:1\n", encoding="utf-8")
        tampered = run("verify", "--repo", str(repo), "--pub", str(TMP / "keys/repo.pub"))
        check("tampered compose rejected", tampered.returncode != 0)

        # ── added_at / updated_at metadata ───────────────────────────────
        os.environ["SOURCE_DATE_EPOCH"] = "1700000000"
        # start fresh to ensure deterministic timestamps
        (repo / "index.json").unlink(missing_ok=True)
        build_meta = run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        check("build with metadata", build_meta.returncode == 0, build_meta.stderr)
        index = json.loads((repo / "index.json").read_text())
        entry = index["packages"][0]
        iso_re = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
        check("added_at present", entry.get("added_at") is not None)
        check("updated_at present", entry.get("updated_at") is not None)
        check("added_at ISO", bool(iso_re.match(entry.get("added_at", ""))))
        check("updated_at ISO", bool(iso_re.match(entry.get("updated_at", ""))))
        # new package: both equal
        check("new package added_at == updated_at", entry.get("added_at") == entry.get("updated_at"))
        # no-op build keeps fields
        before = json.dumps(entry, sort_keys=True)
        build_noop = run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        check("no-op build stays unchanged", "(unchanged)" in build_noop.stdout)
        index2 = json.loads((repo / "index.json").read_text())
        entry2 = index2["packages"][0]
        check("added_at unchanged after no-op", entry2.get("added_at") == entry.get("added_at"))
        check("updated_at unchanged after no-op", entry2.get("updated_at") == entry.get("updated_at"))
        # bump manifest → updated_at changes
        (pkg / "manifest.json").write_text(
            json.dumps({**json.loads((pkg / "manifest.json").read_text()), "version": "1.0.1"}), encoding="utf-8"
        )
        os.environ["SOURCE_DATE_EPOCH"] = "1700000100"
        build_bump = run("build", "--repo", str(repo), "--base-url", "https://example.test/repo")
        check("build after bump", build_bump.returncode == 0)
        index3 = json.loads((repo / "index.json").read_text())
        entry3 = index3["packages"][0]
        check("added_at preserved after bump", entry3.get("added_at") == entry.get("added_at"))
        check("updated_at changed after bump", entry3.get("updated_at") != entry.get("updated_at"))
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
