#!/usr/bin/env python3
"""Manifest dependency graph: requires[] validation, install order, cycles.

ethos-packages#225 — the audit asked for a `depends[]` field; the repository
already declares inter-package dependencies as `requires[]` (schema 2), which
`package_installer._ensure_requires` resolves recursively at install time. This
test pins the repository-side contract: `ethos-pack lint` rejects requires[] on
unknown ids / self-references / malformed lists and cycles, and
`ethos-pack order` prints a deterministic topological install order.

Run: python3 -m unittest tests.test_manifest_deps -v
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "scripts" / "ethos-pack"

COMPOSE = (
    "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n"
    "    mem_limit: 256m\n"
    '    healthcheck:\n      test: ["CMD", "true"]\n'
)


def _manifest(pkg_id: str, requires=None) -> dict:
    manifest = {
        "id": pkg_id,
        "name": pkg_id.replace("-", " ").title(),
        "version": "1.0.0",
        "description": f"{pkg_id} demo package",
        "icon": "📦",
        "category": "tools",
        "author": "Test",
        "min_ethos_version": "2.0.0",
        "compose": "docker-compose.yml",
        "changelog": "1.0.0: initial release",
    }
    if requires is not None:
        manifest["requires"] = requires
    return manifest


class ManifestDepsTest(unittest.TestCase):
    """Fresh fixture repo per test — mutation tests never leak into each other."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ethos-manifest-deps-"))
        self.repo = self.tmp / "repo"
        # base <- mid <- top, plus an independent package (multiple roots).
        self._write_pkg("base-pkg")
        self._write_pkg("mid-pkg", requires=["base-pkg"])
        self._write_pkg("top-pkg", requires=["mid-pkg", "base-pkg"])
        self._write_pkg("solo-pkg")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_pkg(self, pkg_id: str, requires=None):
        pkg = self.repo / pkg_id
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "docker-compose.yml").write_text(COMPOSE, encoding="utf-8")
        (pkg / "manifest.json").write_text(json.dumps(_manifest(pkg_id, requires)), encoding="utf-8")

    def _run(self, *args):
        return subprocess.run([sys.executable, str(PACK), *args], capture_output=True, text=True)

    def _build(self):
        """build normalizes manifests (compose path → {url, sha256}) — the real
        workflow always builds before linting."""
        result = self._run("build", "--repo", str(self.repo), "--base-url", "https://example.test/repo")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lint_accepts_resolved_requires(self):
        self._build()
        result = self._run("lint", "--repo", str(self.repo))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_order_is_topological_and_deterministic(self):
        first = self._run("order", "--repo", str(self.repo))
        self.assertEqual(first.returncode, 0, first.stderr)
        order = first.stdout.split()
        self.assertEqual(sorted(order), ["base-pkg", "mid-pkg", "solo-pkg", "top-pkg"])
        # Every package installs after everything its requires[] names.
        self.assertLess(order.index("base-pkg"), order.index("mid-pkg"))
        self.assertLess(order.index("mid-pkg"), order.index("top-pkg"))
        self.assertLess(order.index("base-pkg"), order.index("top-pkg"))
        # Deterministic: repeated runs print the same queue.
        second = self._run("order", "--repo", str(self.repo))
        self.assertEqual(first.stdout, second.stdout)

    def test_lint_rejects_requires_on_unknown_package_id(self):
        self._write_pkg("top-pkg", requires=["ghost-pkg"])
        self._build()
        result = self._run("lint", "--repo", str(self.repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown package id", result.stderr)
        self.assertIn("ghost-pkg", result.stderr)

    def test_lint_rejects_self_reference(self):
        self._write_pkg("mid-pkg", requires=["mid-pkg"])
        self._build()
        result = self._run("lint", "--repo", str(self.repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot reference the package itself", result.stderr)

    def test_lint_rejects_malformed_requires(self):
        self._write_pkg("mid-pkg", requires="base-pkg")  # string, not a list
        self._build()
        result = self._run("lint", "--repo", str(self.repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires must be a list of package ids", result.stderr)

    def test_cycle_reported_with_package_list(self):
        # base <-> mid: mid requires base (fixture), base now requires mid.
        self._write_pkg("base-pkg", requires=["mid-pkg"])
        self._build()
        lint = self._run("lint", "--repo", str(self.repo))
        self.assertNotEqual(lint.returncode, 0)
        self.assertIn("dependency cycle", lint.stderr)
        self.assertIn("base-pkg", lint.stderr)
        self.assertIn("mid-pkg", lint.stderr)

        order = self._run("order", "--repo", str(self.repo))
        self.assertNotEqual(order.returncode, 0)
        self.assertIn("dependency cycle", order.stderr)
        self.assertIn("base-pkg", order.stderr)
        self.assertIn("mid-pkg", order.stderr)

    def test_build_carries_requires_into_index(self):
        self._build()
        index = json.loads((self.repo / "index.json").read_text(encoding="utf-8"))
        by_id = {entry["id"]: entry for entry in index["packages"]}
        self.assertEqual(by_id["top-pkg"]["requires"], ["mid-pkg", "base-pkg"])
        self.assertEqual(by_id["base-pkg"]["requires"], [])


if __name__ == "__main__":
    unittest.main()
