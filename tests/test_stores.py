#!/usr/bin/env python3
"""Unit tests for services/json_store.py (TODO.md P0-10 / P4-09).

No server needed: this exercises the storage layer directly.

Pytest-shaped (issue #36) and still runnable standalone:

    .venv/bin/python -m pytest tests/test_stores.py
    .venv/bin/python tests/test_stores.py
"""

import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.json_store import Store  # noqa: E402


def test_missing_file_returns_default(tmp_path: Path):
    store = Store(tmp_path / "a.json", dict)
    assert store.load() == {}
    assert not (tmp_path / "a.json").exists(), "read does not create the file"


def test_round_trip_and_permissions(tmp_path: Path):
    store = Store(tmp_path / "a.json", dict)
    store.save({"hello": "world"})
    assert store.load() == {"hello": "world"}, "round-trip"
    mode = oct(os.stat(tmp_path / "a.json").st_mode & 0o777)
    assert mode == "0o600", f"file mode is 0600, got {mode}"
    assert json.loads((tmp_path / "a.json").read_text()) == {"hello": "world"}, "saved file is valid JSON"


def test_corrupt_file_is_quarantined(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"boards": [1, 2')
    assert Store(bad, dict).load() == {}, "corrupt file returns default"
    quarantined = list(tmp_path.glob("bad.corrupt-*.json"))
    assert len(quarantined) == 1, f"corrupt file was quarantined: {quarantined}"
    assert quarantined[0].read_text().startswith('{"boards"'), "quarantined file keeps the damaged bytes"
    assert not bad.exists(), "original path is gone after quarantine"


def test_concurrent_updates_are_atomic(tmp_path: Path):
    # Every increment must survive (atomic read-modify-write).
    cstore = Store(tmp_path / "counter.json", dict)
    cstore.save({"n": 0})

    def worker() -> None:
        for _ in range(50):
            cstore.update(lambda d: d.__setitem__("n", d["n"] + 1))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert cstore.load()["n"] == 1000, f"20 threads x 50 updates == 1000, got {cstore.load()['n']}"


def test_future_version_is_never_overwritten(tmp_path: Path):
    versioned = tmp_path / "v.json"
    versioned.write_text(json.dumps({"version": 99, "data": "future"}))
    vstore = Store(versioned, dict, version=1)
    assert vstore.load() == {}, "future version load returns default"
    assert json.loads(versioned.read_text())["version"] == 99, "future version file untouched"
    vstore.save({"after": True})
    assert json.loads(versioned.read_text())["version"] == 99, "save does not downgrade version"
    assert json.loads(versioned.read_text())["data"] == "future", "save does not destroy existing data"


def test_update_persists_mutations(tmp_path: Path):
    # update() persists even when the mutator returns None.
    ustore = Store(tmp_path / "u.json", dict)
    ustore.update(lambda d: d.__setitem__("k", 1))
    assert ustore.load() == {"k": 1}


def test_load_returns_a_deep_copy(tmp_path: Path):
    # Callers cannot mutate the store by accident.
    iso = Store(tmp_path / "iso.json", dict)
    iso.save({"list": [1]})
    snapshot = iso.load()
    snapshot["list"].append(2)
    assert iso.load() == {"list": [1]}


if __name__ == "__main__":
    import conftest  # noqa: E402  — sibling module; resolves when run as a script

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
