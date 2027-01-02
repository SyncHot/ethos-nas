#!/usr/bin/env python3
"""Package schema i18n contract: metadata/catalogs preserved, invalid shapes rejected."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.package_schema import PackageError, validate_manifest  # noqa: E402

HEX = "a" * 64
BASE = {
    "id": "i18n-native",
    "name": "Demo Native",
    "version": "1.0.0",
    "description": "A native UI demo",
    "icon": "D",
    "files": [
        {"url": "https://x/app.js", "sha256": HEX, "path": "frontend/app.js"},
        {"url": "https://x/en.json", "sha256": HEX, "path": "frontend/locales/en.json"},
        {"url": "https://x/pl.json", "sha256": HEX, "path": "frontend/locales/pl.json"},
    ],
    "ui": {"mode": "native", "entry": "frontend/app.js"},
    "i18n": {
        "default": "en",
        "metadata": {"pl": {"name": "Demo PL", "description": "Polski opis"}},
        "catalogs": {"en": "frontend/locales/en.json", "pl": "frontend/locales/pl.json"},
    },
}
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _rejects(manifest):
    try:
        validate_manifest(manifest)
    except PackageError:
        return True
    return False


def main() -> int:
    out = validate_manifest(dict(BASE))
    check("valid i18n manifest normalizes", out["i18n"]["metadata"]["pl"]["name"] == "Demo PL")
    check("catalog paths are preserved as safe relative paths", out["i18n"]["catalogs"]["pl"] == "frontend/locales/pl.json")
    no_i18n = {k: v for k, v in BASE.items() if k != "i18n"}
    check("manifest without i18n still validates", "i18n" not in validate_manifest(no_i18n))
    check("metadata-only i18n accepted", validate_manifest({**BASE, "i18n": {"default": "en", "metadata": {"pl": {"name": "X"}}}})["i18n"]["default"] == "en")
    check("missing default rejected", _rejects({**BASE, "i18n": {"metadata": {}}}))
    check("non-string metadata rejected", _rejects({**BASE, "i18n": {"default": "en", "metadata": {"pl": {"name": 3}}}}))
    check("catalog outside files[] rejected", _rejects({**BASE, "files": BASE["files"][:2]}))
    check("catalog traversal rejected", _rejects({**BASE, "i18n": {"default": "en", "catalogs": {"en": "../en.json"}}}))
    check("catalogs missing default locale rejected", _rejects({**BASE, "i18n": {"default": "en", "catalogs": {"pl": "frontend/locales/pl.json"}}}))
    check("metadata values trimmed? preserves description", out["i18n"]["metadata"]["pl"]["description"] == "Polski opis")

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
