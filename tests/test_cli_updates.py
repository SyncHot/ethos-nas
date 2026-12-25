#!/usr/bin/env python3
"""ethos-pack updates — semver-aware update list against index.json.

ethos-packages#223 — Package Center parity: QTS signals 'update available' per
package; the catalog had no way to ask which installed packages have a newer
release in index.json. This test pins the new `ethos-pack updates` contract:
one JSON row {id, current, latest, signed} per installed package present in
the catalog, numeric-aware semver comparison (1.10.0 > 1.9.0), the signature
gate (--pub verifies index.json before updates are reported; an invalid
signature refuses with exit 2), and --strict exiting non-zero when at least
one update is available.

Run: python3 -m unittest tests.test_cli_updates -v
"""

import base64
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "scripts" / "ethos-pack"


def _load_module():
    loader = SourceFileLoader("ethos_pack_cli", str(PACK))
    import importlib.util

    spec = importlib.util.spec_from_loader("ethos_pack_cli", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class UpdatesCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ethos-pack-updates-test-"))
        # Throwaway keypair — the test signs its own fixture indexes.
        cls.private = Ed25519PrivateKey.generate()
        cls.pub_path = cls.tmp / "repo.pub"
        cls.pub_path.write_bytes(base64.b64encode(cls.private.public_key().public_bytes_raw()) + b"\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="ethos-pack-up-", dir=self.tmp)) / "repo"
        self.repo.mkdir(parents=True)
        self.installed_path = Path(tempfile.mkdtemp(prefix="ethos-pack-inst-", dir=self.tmp)) / "installed.json"

    def run_pack(self, *args):
        return subprocess.run([sys.executable, str(PACK), *args], capture_output=True, text=True)

    def make_index(self, packages: list[dict], sign: bool = True):
        index = {"schema": 1, "name": "test", "publisher": "Test", "packages": packages}
        payload = json.dumps(index).encode("utf-8")
        (self.repo / "index.json").write_bytes(payload)
        if sign:
            signature = self.private.sign(payload)
            (self.repo / "index.json.sig").write_bytes(base64.b64encode(signature) + b"\n")

    def write_installed(self, items):
        self.installed_path.write_text(json.dumps({"version": 1, "items": items}), encoding="utf-8")

    def test_updates_lists_json_rows(self):
        self.make_index(
            [
                {"id": "demo", "version": "2.0.0"},
                {"id": "other", "version": "1.5.0"},
            ]
        )
        self.write_installed(
            [
                {"id": "demo", "version": "1.9.0"},
                {"id": "other", "version": "1.5.0"},
                {"id": "gone", "version": "0.1.0"},  # not in the catalog
            ]
        )
        result = self.run_pack(
            "updates",
            "--repo",
            str(self.repo),
            "--installed",
            str(self.installed_path),
            "--pub",
            str(self.pub_path),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual(
            rows,
            [
                {"id": "demo", "current": "1.9.0", "latest": "2.0.0", "signed": True},
                {"id": "other", "current": "1.5.0", "latest": "1.5.0", "signed": True},
            ],
        )
        self.assertIn("not in this catalog", result.stderr)

    def test_strict_exit_code(self):
        self.make_index([{"id": "demo", "version": "2.0.0"}])
        self.write_installed([{"id": "demo", "version": "1.9.0"}])
        args = (
            "updates",
            "--repo",
            str(self.repo),
            "--installed",
            str(self.installed_path),
            "--pub",
            str(self.pub_path),
        )
        with_update = self.run_pack(*args, "--strict")
        self.assertEqual(with_update.returncode, 1, with_update.stderr)
        # Same catalog, install already current → --strict stays green.
        self.write_installed([{"id": "demo", "version": "2.0.0"}])
        up_to_date = self.run_pack(*args, "--strict")
        self.assertEqual(up_to_date.returncode, 0, up_to_date.stderr)
        rows = json.loads(up_to_date.stdout)
        self.assertEqual(rows[0]["current"], "2.0.0")

    def test_semver_comparison_unit(self):
        module = _load_module()
        self.assertTrue(module._newer_release("1.10.0", "1.9.0"))  # numeric, not lexical
        self.assertFalse(module._newer_release("1.9.0", "1.10.0"))
        self.assertFalse(module._newer_release("1.0.0", "1.0.0"))
        self.assertTrue(module._newer_release("1.0.1", "1.0.0"))
        self.assertTrue(module._newer_release("2.0.0", ""))  # unknown install → update
        self.assertFalse(module._newer_release("not-a-version", "1.0.0"))

    def test_invalid_signature_refuses_to_report(self):
        self.make_index([{"id": "demo", "version": "2.0.0"}])
        self.write_installed([{"id": "demo", "version": "1.9.0"}])
        # Tamper with the signed index after signing.
        tampered = json.loads((self.repo / "index.json").read_text())
        tampered["packages"][0]["version"] = "9.9.9"
        (self.repo / "index.json").write_text(json.dumps(tampered), encoding="utf-8")
        result = self.run_pack(
            "updates",
            "--repo",
            str(self.repo),
            "--installed",
            str(self.installed_path),
            "--pub",
            str(self.pub_path),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid", result.stderr)
        self.assertEqual(result.stdout.strip(), "")

    def test_unsigned_mode_marks_signed_false(self):
        self.make_index([{"id": "demo", "version": "2.0.0"}], sign=False)
        # Bare-list installed state (legacy shape) must also parse.
        self.installed_path.write_text(json.dumps([{"id": "demo", "version": "1.9.0"}]), encoding="utf-8")
        result = self.run_pack("updates", "--repo", str(self.repo), "--installed", str(self.installed_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual(rows[0]["signed"], False)
        self.assertIn("NOT verified", result.stderr)
        strict = self.run_pack(
            "updates",
            "--repo",
            str(self.repo),
            "--installed",
            str(self.installed_path),
            "--strict",
        )
        self.assertEqual(strict.returncode, 1, strict.stderr)


if __name__ == "__main__":
    unittest.main()
