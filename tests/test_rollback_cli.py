#!/usr/bin/env python3
"""ethos-pack rollback — rollback-release from a known-good commit.

ethos-packages#224 — the rollback runbook (docs/rollback.md) was 100% manual:
git archaeology, content restore, version bump, changelog prepend, rebuild and
re-sign. This test pins the new `ethos-pack rollback` contract: fix-forward
version bump from the broken release, ROLLBACK changelog entry keyed by the new
version (lint rule #226), content restored from the good sha (files added after
it are dropped), index rebuilt and — with --key/--pub — signed and verified.

Run: python3 -m unittest tests.test_rollback_cli -v
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "scripts" / "ethos-pack"

GOOD_COMPOSE = "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n"
BAD_COMPOSE = "services:\n  app:\n    image: nginx:1.28-broken\n    restart: unless-stopped\n"


def _load_module():
    loader = SourceFileLoader("ethos_pack_cli", str(PACK))
    spec = importlib.util.spec_from_loader("ethos_pack_cli", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _manifest(version: str, changelog: str) -> dict:
    return {
        "id": "demo-pkg",
        "name": "Demo",
        "version": version,
        "description": "Demo package",
        "icon": "📦",
        "category": "tools",
        "author": "Test",
        "compose": "docker-compose.yml",
        "changelog": changelog,
    }


class RollbackCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ethos-pack-rollback-test-"))
        cls.source_repo = cls.tmp / "repo-src"
        cls.pkg = cls.source_repo / "demo-pkg"
        cls.pkg.mkdir(parents=True)
        cls.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.test",
        }

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(cls.source_repo), *args], capture_output=True, text=True, env=cls.env
            )

        cls.git = git
        git("init", "-q", "-b", "main")
        (cls.pkg / "docker-compose.yml").write_text(GOOD_COMPOSE, encoding="utf-8")
        (cls.pkg / "manifest.json").write_text(
            json.dumps(_manifest("1.0.0", "1.0.0: initial release")), encoding="utf-8"
        )
        git("add", "-A")
        git("commit", "-q", "-m", "good 1.0.0")
        cls.good_sha = git("rev-parse", "HEAD").stdout.strip()

        # Broken release 1.1.0: changed compose + a file added after the good sha.
        (cls.pkg / "docker-compose.yml").write_text(BAD_COMPOSE, encoding="utf-8")
        (cls.pkg / "broken-extra.txt").write_text("added by the broken release\n", encoding="utf-8")
        (cls.pkg / "manifest.json").write_text(
            json.dumps(_manifest("1.1.0", "1.1.0: broke the container")), encoding="utf-8"
        )
        git("add", "-A")
        git("commit", "-q", "-m", "broken 1.1.0")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # Each test mutates its own copy of the fixture repo.
        self.repo = Path(tempfile.mkdtemp(prefix="ethos-pack-rb-", dir=self.tmp)) / "repo"
        shutil.copytree(self.source_repo, self.repo)
        self.pkg = self.repo / "demo-pkg"
        keys = self.repo.parent / "keys"
        result = self.run_pack(*["keygen", "--out-dir", str(keys)])
        assert result.returncode == 0, result.stderr

    def run_pack(self, *args):
        return subprocess.run([sys.executable, str(PACK), *args], capture_output=True, text=True)

    def test_bump_version_unit(self):
        module = _load_module()
        self.assertEqual(module._bump_version("1.4.0", "patch"), "1.4.1")
        self.assertEqual(module._bump_version("1.4.0", "minor"), "1.5.0")
        self.assertEqual(module._bump_version("1.4.0", "major"), "2.0.0")
        with self.assertRaises(ValueError):
            module._bump_version("not-a-version", "patch")

    def test_rollback_restores_content_bumps_and_prepends_changelog(self):
        build = self.run_pack("build", "--repo", str(self.repo), "--base-url", "https://example.test/repo")
        self.assertEqual(build.returncode, 0, build.stderr)
        # build normalizes manifests — commit them like the real workflow does
        # (docs/rollback.md: commit the manifest the build wrote).
        commit = subprocess.run(
            ["git", "-C", str(self.repo), "add", "-A"], capture_output=True, text=True, env=self.env
        )
        self.assertEqual(commit.returncode, 0, commit.stderr)
        commit = subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-q", "-m", "build"], capture_output=True, text=True, env=self.env
        )
        self.assertEqual(commit.returncode, 0, commit.stderr)

        result = self.run_pack(
            "rollback",
            "--repo",
            str(self.repo),
            "demo-pkg",
            "--to",
            self.good_sha,
            "--reason",
            "container fails to start",
            "--key",
            str(self.repo.parent / "keys/repo.key"),
            "--pub",
            str(self.repo.parent / "keys/repo.pub"),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

        manifest = json.loads((self.pkg / "manifest.json").read_text(encoding="utf-8"))
        # AC1: fix-forward patch bump from the broken version (1.1.0 → 1.1.1).
        self.assertEqual(manifest["version"], "1.1.1")
        changelog = manifest["changelog"]
        self.assertTrue(changelog.startswith("1.1.1: ROLLBACK:"), changelog[:120])
        self.assertIn(self.good_sha[:12], changelog)
        self.assertIn("container fails to start", changelog)
        self.assertIn("1.1.0 było zepsute", changelog)
        # The changelog comes from the restored (good) content — the broken
        # release's own entry was part of the bad content and is superseded by
        # the ROLLBACK entry, which names the broken version and the reason.
        self.assertIn("1.0.0: initial release", changelog)
        # Content restored from the good sha; file added after it is dropped.
        self.assertEqual((self.pkg / "docker-compose.yml").read_text(encoding="utf-8"), GOOD_COMPOSE)
        self.assertFalse((self.pkg / "broken-extra.txt").exists())

        # AC2: index rebuilt for the new version and verify passes (signed).
        index = json.loads((self.repo / "index.json").read_text(encoding="utf-8"))
        entry = next(p for p in index["packages"] if p["id"] == "demo-pkg")
        self.assertEqual(entry["version"], "1.1.1")
        verify = self.run_pack("verify", "--repo", str(self.repo), "--pub", str(self.repo.parent / "keys/repo.pub"))
        self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_rollback_rejects_dirty_package_dir(self):
        (self.pkg / "docker-compose.yml").write_text(BAD_COMPOSE + "\n# local edit\n", encoding="utf-8")
        result = self.run_pack("rollback", "--repo", str(self.repo), "demo-pkg", "--to", self.good_sha)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uncommitted changes", result.stderr)

    def test_rollback_rejects_unknown_sha(self):
        result = self.run_pack("rollback", "--repo", str(self.repo), "demo-pkg", "--to", "deadbeefdeadbeef")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a known commit", result.stderr)


if __name__ == "__main__":
    unittest.main()
