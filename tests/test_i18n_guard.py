import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = REPO_ROOT / "frontend" / "static" / "locales"
SCRIPT = REPO_ROOT / "scripts" / "check_i18n.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("check_i18n", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _fixture(root: Path, *, en=None, pl=None, index=None):
    _write(root / "index.json", index if index is not None else {
        "default": "en",
        "locales": [
            {"code": "en", "label": "English", "dir": "ltr"},
            {"code": "pl", "label": "Polski", "dir": "ltr"},
        ],
    })
    _write(root / "en.json", en if en is not None else {
        "hello": "Hello {name}",
        "common.items.one": "{count} item",
        "common.items.other": "{count} items",
    })
    _write(root / "pl.json", pl if pl is not None else {
        "hello": "Witaj {name}",
        "common.items.one": "{count} element",
        "common.items.other": "{count} elementów",
    })


def test_real_catalogs_are_consistent():
    findings = guard.check_locales_dir(LOCALES_DIR)
    assert findings == [], findings


def test_guard_detects_missing_index(tmp_path):
    findings = guard.check_locales_dir(tmp_path)
    assert any("missing locale index" in item for item in findings)


def test_guard_detects_key_parity(tmp_path):
    _fixture(tmp_path, pl={"hello": "Witaj {name}"})
    findings = guard.check_locales_dir(tmp_path)
    assert any("missing key 'common.items.one'" in item for item in findings)
    assert any("missing plural family" in item for item in findings)


def test_guard_detects_placeholder_and_empty_value(tmp_path):
    _fixture(tmp_path, pl={
        "hello": "Witaj bez parametru",
        "common.items.one": "{count} element",
        "common.items.other": "",
    })
    findings = guard.check_locales_dir(tmp_path)
    assert any("placeholders" in item for item in findings)
    assert any("empty value" in item for item in findings)


def test_guard_requires_one_and_other_plural_forms(tmp_path):
    _fixture(tmp_path, en={
        "hello": "Hello {name}",
        "common.items.one": "{count} item",
    }, pl={
        "hello": "Witaj {name}",
        "common.items.one": "{count} element",
    })
    findings = guard.check_locales_dir(tmp_path)
    assert any("has no .other fallback" in item for item in findings)


def test_guard_rejects_index_as_locale(tmp_path):
    index = {"default": "en", "locales": [{"code": "en", "label": "English", "dir": "ltr"}, {"code": "index", "label": "Index", "dir": "ltr"}]}
    _fixture(tmp_path, index=index)
    findings = guard.check_locales_dir(tmp_path)
    assert any("reserved" in item for item in findings)


def test_guard_detects_html_missing_key(tmp_path):
    root = tmp_path / "locales"
    _fixture(root)
    html = tmp_path / "index.html"
    html.write_text('<div data-i18n="hello">Hello</div><span data-i18n-placeholder="missing.key"></span>', encoding="utf-8")
    findings = guard.check_locales_dir(root, html_files=[html])
    assert any("missing.key" in item for item in findings)


def test_guard_accepts_valid_html_reference(tmp_path):
    root = tmp_path / "locales"
    _fixture(root)
    html = tmp_path / "index.html"
    html.write_text('<div data-i18n="hello">Hello</div><input data-i18n-placeholder="hello">', encoding="utf-8")
    findings = guard.check_locales_dir(root, html_files=[html])
    assert findings == [], findings


def main() -> int:
    import tempfile

    failures: list[str] = []
    real = guard.check_locales_dir(LOCALES_DIR)
    if real:
        failures.append(f"real catalogs: {real}")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "locales"
        _fixture(root)
        if guard.check_locales_dir(root):
            failures.append("valid fixture reported findings")
        _fixture(root, pl={"hello": "Witaj bez parametru"})
        if not any("missing key" in f for f in guard.check_locales_dir(root)):
            failures.append("missing key not detected")
        root2 = Path(tmp) / "broken"
        _fixture(root2, en={"hello": "Hello {name}", "common.items.one": "{count} item"},
                 pl={"hello": "Witaj {name}", "common.items.one": "{count} element"})
        if not any("other" in f for f in guard.check_locales_dir(root2)):
            failures.append("missing plural .other not detected")
    if failures:
        print("FAIL:", "; ".join(failures))
        return 1
    print("i18n guard checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
