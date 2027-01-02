#!/usr/bin/env python3
"""Store schema versions and the migration hook (TODO.md P5-05).

Runs in-process against a temp dir — no server needed.

Pytest-shaped (issue #36) and still runnable standalone:

    .venv/bin/python -m pytest tests/test_store_migrations.py
    .venv/bin/python tests/test_store_migrations.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services import json_store  # noqa: E402


def test_save_stamps_the_schema_version(tmp_path: Path):
    path = tmp_path / "widgets.json"
    store = json_store.get(path, dict, version=2)
    store.save({"items": []})
    assert json.loads(path.read_text())["version"] == 2


def test_migration_runs_persists_and_backs_up(tmp_path: Path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"version": 1, "name": "old"}))

    def migrate_v2(old: int, new: int, data: dict) -> dict:
        data["renamed"] = data.pop("name")
        data["migrated_from"] = old
        return data

    store = json_store.get(path, dict, version=2, migrate=migrate_v2)
    loaded = store.load()
    assert loaded.get("renamed") == "old" and "name" not in loaded, str(loaded)
    assert json.loads(path.read_text()).get("version") == 2, "migrator result is persisted"
    assert any(p.name.startswith("legacy.v1-") for p in tmp_path.iterdir()), (
        f"pre-migration backup kept: {[p.name for p in tmp_path.iterdir()]}"
    )
    assert store.load() == loaded, "second load does not re-migrate"


def test_failed_migration_leaves_the_file_untouched(tmp_path: Path):
    path = tmp_path / "broken.json"
    original = {"version": 1, "keep": True}
    path.write_text(json.dumps(original))

    def boom(old: int, new: int, data: dict) -> dict:
        raise RuntimeError("nope")

    store = json_store.get(path, dict, version=2, migrate=boom)
    assert store.load() == {}, "failed migration returns the default"
    assert json.loads(path.read_text()) == original, "failed migration leaves data untouched"


def test_newer_version_is_refused(tmp_path: Path):
    path = tmp_path / "future.json"
    path.write_text(json.dumps({"version": 9, "precious": True}))
    store = json_store.get(path, dict, version=2)
    assert store.load() == {}, "newer version is refused"
    assert json.loads(path.read_text())["precious"] is True, "newer file left intact"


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


def test_missing_migrator_is_tolerated(tmp_path: Path):
    path = tmp_path / "shapeless.json"
    path.write_text(json.dumps({"version": 1, "value": 7}))
    store = json_store.get(path, dict, version=2)
    assert store.load().get("value") == 7, "no migrator still loads the data"


def test_registry_reports_versions_and_migrators(tmp_path: Path):
    # The registry report feeds /system/doctor; create a store here so the
    # check does not depend on test ordering inside one pytest process.
    path = tmp_path / "reported.json"
    json_store.get(path, dict, version=3, migrate=lambda old, new, data: data).save({"x": 1})
    report = {Path(e["path"]).name: e for e in json_store.store_registry_report()}
    entry = report.get("reported.json", {})
    assert entry.get("version") == 3, str(entry)
    assert entry.get("migrator") is True, str(entry)


if __name__ == "__main__":
    import conftest  # noqa: E402  — sibling module; resolves when run as a script

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
