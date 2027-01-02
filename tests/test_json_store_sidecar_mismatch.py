#!/usr/bin/env python3
"""Regression test for json_store sidecar checksum mismatch handling.

Bug #1165: stale sidecar caused quarantine of healthy store.
"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.json_store import Store  # noqa: E402


def test_sidecar_mismatch_does_not_quarantine(tmp_path: Path):
    path = tmp_path / "mismatch.json"
    store = Store(path, dict, version=1)
    store.save({"key": "value"})
    # ensure file and sidecar exist
    assert path.exists()
    sidecar = path.with_name(path.name + ".sha256")
    assert sidecar.exists()

    # corrupt sidecar with wrong digest
    sidecar.write_text("0" * 64 + "\n", encoding="utf-8")

    # load should NOT quarantine the file, should return data and fix sidecar
    data = store.load()
    assert data == {"key": "value", "version": 1}, f"load returned {data}"
    assert path.exists(), "main file must not be quarantined"
    # no corrupt file created
    corrupt_files = list(tmp_path.glob("mismatch.corrupt-*.json"))
    assert len(corrupt_files) == 0, f"unexpected quarantine: {corrupt_files}"

    # sidecar should have been regenerated to correct digest
    raw = path.read_bytes()
    expected_digest = hashlib.sha256(raw).hexdigest()
    actual_digest = sidecar.read_text(encoding="utf-8").strip()
    assert actual_digest == expected_digest, "sidecar was not regenerated"


def test_sidecar_write_is_atomic(tmp_path: Path):
    path = tmp_path / "atomic.json"
    store = Store(path, dict, version=1)
    store.save({"x": 42})
    sidecar = path.with_name(path.name + ".sha256")
    assert sidecar.exists()
    # sidecar should be valid hex
    digest = sidecar.read_text(encoding="utf-8").strip()
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    # file content matches digest
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest


if __name__ == "__main__":
    import conftest  # noqa: E402

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
