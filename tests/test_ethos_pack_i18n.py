"""ethos-pack i18n contract: normalize, build index metadata and lint errors."""

import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK = REPO_ROOT / "scripts" / "ethos-pack"


def _load_pack():
    loader = importlib.machinery.SourceFileLoader("ethos_pack_i18n", str(PACK))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError(f"cannot load {PACK}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


pack = _load_pack()


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _package(tmp_path: Path, *, catalog_pl=None):
    pkg = tmp_path / "i18n-demo"
    _write(pkg / "frontend" / "locales" / "en.json", {
        "hello": "Hello {name}",
        "files.one": "{count} file",
        "files.other": "{count} files",
    })
    _write(pkg / "frontend" / "locales" / "pl.json", catalog_pl if catalog_pl is not None else {
        "hello": "Witaj {name}",
        "files.one": "{count} plik",
        "files.other": "{count} plików",
    })
    (pkg / "frontend" / "app.js").write_text("export function render() {}\n", encoding="utf-8")
    manifest = {
        "id": "i18n-demo",
        "name": "I18n Demo",
        "version": "1.0.0",
        "description": "English description",
        "icon": "D",
        "category": "tools",
        "author": "Test",
        "min_ethos_version": "2.0.0",
        "changelog": "1.0.0: initial release",
        "ui": {"mode": "native", "entry": "frontend/app.js"},
        "files": [
            {"path": "frontend/app.js"},
            {"path": "frontend/locales/en.json"},
            {"path": "frontend/locales/pl.json"},
        ],
        "i18n": {
            "default": "en",
            "metadata": {"pl": {"name": "Demo i18n", "description": "Polski opis"}},
            "catalogs": {
                "en": "frontend/locales/en.json",
                "pl": "frontend/locales/pl.json",
            },
        },
    }
    _write(pkg / "manifest.json", manifest)
    return pkg, manifest


def test_normalize_and_build_index_carry_i18n(tmp_path):
    repo = tmp_path / "repo"
    pkg, _manifest = _package(repo)
    assert pack.cmd_build(argparse.Namespace(repo=str(repo), base_url="https://example.test/repo")) == 0
    index = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    entry = index["packages"][0]
    assert entry["i18n"]["metadata"]["pl"]["name"] == "Demo i18n"
    assert entry["i18n"]["catalogs"]["pl"] == "frontend/locales/pl.json"
    normalized = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    assert normalized["i18n"]["default"] == "en"
    assert normalized["i18n"]["metadata"]["pl"]["description"] == "Polski opis"


def test_manifest_without_i18n_still_builds(tmp_path):
    repo = tmp_path / "repo"
    pkg, manifest = _package(repo)
    del manifest["i18n"]
    _write(pkg / "manifest.json", manifest)
    assert pack.cmd_build(argparse.Namespace(repo=str(repo), base_url="https://example.test/repo")) == 0
    index = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert "i18n" not in index["packages"][0]


def test_rejects_catalog_not_in_files_and_bad_parity(tmp_path):
    repo = tmp_path / "repo"
    pkg, manifest = _package(repo)
    manifest["files"] = [item for item in manifest["files"] if item["path"] != "frontend/locales/pl.json"]
    _write(pkg / "manifest.json", manifest)
    try:
        pack._normalize_manifest(pkg, manifest, "https://example.test/repo")
    except ValueError as exc:
        assert "must be listed in files[]" in str(exc)
    else:
        raise AssertionError("catalog outside files[] accepted")

    pkg2, manifest2 = _package(tmp_path / "repo2")
    pack._write_json(pkg2 / "frontend" / "locales" / "pl.json", {"hello": "Witaj bez parametru"})
    manifest2["i18n"]["metadata"] = {"pl": {"name": "Demo i18n"}}
    _write(pkg2 / "manifest.json", manifest2)
    errors, _warnings = pack._lint_manifest(pkg2, manifest2)
    assert any("missing keys" in error for error in errors), errors


def test_rejects_placeholder_mismatch_and_bad_metadata(tmp_path):
    pkg, manifest = _package(tmp_path / "repo3", catalog_pl={
        "hello": "Witaj {name}",
        "files.one": "{count} plik",
        "files.other": "{other} plików",
    })
    try:
        pack._normalize_manifest(pkg, manifest, "https://example.test/repo")
    except ValueError as exc:
        assert "placeholders" in str(exc)
    else:
        raise AssertionError("placeholder mismatch accepted")

    manifest["i18n"]["metadata"]["pl"]["description"] = 123
    _write(pkg / "manifest.json", manifest)
    errors, _warnings = pack._lint_manifest(pkg, manifest)
    assert any("must be a string" in error for error in errors), errors


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_normalize_and_build_index_carry_i18n(root / "a")
        test_manifest_without_i18n_still_builds(root / "b")
        test_rejects_catalog_not_in_files_and_bad_parity(root / "c")
        test_rejects_placeholder_mismatch_and_bad_metadata(root / "d")
    print("ethos-pack i18n checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
