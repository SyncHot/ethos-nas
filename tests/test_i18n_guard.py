import json
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = REPO_ROOT / "frontend" / "static" / "locales"
EN_PATH = LOCALES_DIR / "en.json"
PL_PATH = LOCALES_DIR / "pl.json"
REGISTRY_PATH = REPO_ROOT / "frontend" / "static" / "core" / "registry.js"


def load_json(p):
    return json.loads(p.read_text(encoding="utf-8"))


def test_locale_files_exist():
    assert EN_PATH.exists(), "en.json missing"
    assert PL_PATH.exists(), "pl.json missing"


def test_locale_keys_match():
    en = load_json(EN_PATH)
    pl = load_json(PL_PATH)
    assert set(en.keys()) == set(pl.keys()), "PL/EN keys diverge"
    # both non-empty
    assert len(en) >= 5, "locale too small"


def test_app_registry_uses_t():
    txt = REGISTRY_PATH.read_text(encoding="utf-8")
    # registry must import t and use it for titles
    assert "import { t } from './i18n.js'" in txt or "import { t } from" in txt
    # at least one title uses t()
    assert "title: t(" in txt, "registry titles not using t()"
    # no hardcoded Polish in registry
    assert "Przegląd" not in txt and "Ustawienia" not in txt


def test_locale_has_core_apps():
    en = load_json(EN_PATH)
    # 5 main core apps: overview, files, terminal, logs, storage
    required = [
        "app.overview.title",
        "app.files.title",
        "app.terminal.title",
        "app.logs.title",
        "app.storage.title",
    ]
    for k in required:
        assert k in en, f"missing core key {k}"
        assert k in load_json(PL_PATH), f"PL missing {k}"


def test_i18n_framework_present():
    i18n_path = REPO_ROOT / "frontend" / "static" / "core" / "i18n.js"
    assert i18n_path.exists()
    txt = i18n_path.read_text(encoding="utf-8")
    assert "export async function initI18n" in txt
    assert "export async function setLocale" in txt
    assert "export function t(" in txt