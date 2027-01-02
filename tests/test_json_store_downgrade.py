#!/usr/bin/env python3
"""Regression test for json_store downgrade guard.

Ensures that save()/update() do not overwrite a file with a newer schema version.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services import json_store  # noqa: E402


def test_downgrade_guard_prevents_save_and_update(tmp_path: Path):
    path = tmp_path / "future2.json"
    original = {"version": 9, "items": [1]}
    path.write_text(json.dumps(original))
    store = json_store.get(path, dict, version=2)
    # load triggers downgrade guard and sets flag
    assert store.load() == {}, "load returns default for newer version"
    # save must not overwrite the file
    store.save({"newkey": "value", "version": 2})
    current = json.loads(path.read_text())
    assert current["version"] == 9, "save did not downgrade version"
    assert current.get("items") == [1], "save did not destroy existing data"
    assert "newkey" not in current, "save did not add new data"
    # update must also not overwrite
    store.update(lambda d: d.setdefault("another", 123))
    current = json.loads(path.read_text())
    assert current["version"] == 9, "update did not downgrade version"
    assert current.get("items") == [1], "update did not destroy existing data"
    assert "another" not in current, "update did not add new data"


if __name__ == "__main__":
    import conftest  # noqa: E402

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
