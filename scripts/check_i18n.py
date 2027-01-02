#!/usr/bin/env python3
"""Validate EthOS locale catalogs and static data-i18n references.

Rules (see docs/i18n.md):
  • frontend/static/locales/index.json is the single source of truth: it must
    declare a default locale and a non-empty, duplicate-free locale list.
  • Every declared locale has <code>.json with string values only.
  • All catalogs share the exact same key set, non-empty values, and the same
    {placeholder} names per key.
  • Plural families (<base>.one/.few/.many/.other/...) are present for every
    declared locale with matching placeholder names.
  • data-i18n / data-i18n-* attributes in frontend HTML reference existing keys.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = ROOT / "frontend" / "static" / "locales"
HTML_FILES = [ROOT / "frontend" / "index.html"]
PLURAL_RE = re.compile(r"^(.*)\.(zero|one|two|few|many|other)$")
PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
ATTR_RE = re.compile(r'data-i18n(?:-[a-z-]+)?=["\']([^"\']+)["\']')


def placeholders(value: str) -> set[str]:
    return set(PLACEHOLDER_RE.findall(value))


def check_locales_dir(locales_dir: Path = LOCALES_DIR, html_files: list[Path] | None = None) -> list[str]:
    findings: list[str] = []
    index_path = locales_dir / "index.json"
    if not index_path.is_file():
        return [f"missing locale index: {index_path}"]
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"invalid index.json: {exc}"]
    if not isinstance(index, dict):
        return ["index.json must be a JSON object"]
    default = index.get("default")
    locales = index.get("locales")
    if not isinstance(default, str) or not default.strip():
        findings.append("index.json: missing default locale")
    if not isinstance(locales, list) or not locales:
        findings.append("index.json: locales must be a non-empty list")
        return findings
    codes: list[str] = []
    for i, item in enumerate(locales):
        if not isinstance(item, dict):
            findings.append(f"index.json: locales[{i}] must be an object")
            continue
        code = item.get("code")
        if not isinstance(code, str) or not code.strip():
            findings.append(f"index.json: locales[{i}].code missing")
            continue
        if code == "index":
            findings.append("index.json: locale code 'index' is reserved for the index file")
        if code in codes:
            findings.append(f"index.json: duplicate locale code {code!r}")
        codes.append(code)
        if not isinstance(item.get("label"), str) or not item["label"].strip():
            findings.append(f"index.json: locale {code!r} missing label")
        if item.get("dir") not in (None, "ltr", "rtl"):
            findings.append(f"index.json: locale {code!r} dir must be ltr or rtl")
    if default not in codes:
        findings.append(f"index.json: default {default!r} is not in locales {codes}")

    catalogs: dict[str, dict[str, str]] = {}
    for code in codes:
        path = locales_dir / f"{code}.json"
        if not path.is_file():
            findings.append(f"missing catalog for locale {code!r}: {path.name}")
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            findings.append(f"{path.name}: invalid JSON: {exc}")
            continue
        if not isinstance(raw, dict):
            findings.append(f"{path.name}: catalog must be a JSON object")
            continue
        catalog: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not key.strip():
                findings.append(f"{path.name}: empty/non-string key")
                continue
            if not isinstance(value, str):
                findings.append(f"{path.name}: key {key!r} must map to a string")
                continue
            if not value.strip():
                findings.append(f"{path.name}: key {key!r} has an empty value")
            catalog[key] = value
        catalogs[code] = catalog

    if not catalogs:
        return findings
    reference_code = default if default in catalogs else next(iter(catalogs))
    reference = catalogs[reference_code]
    ref_keys = set(reference)
    for code, catalog in catalogs.items():
        missing = sorted(ref_keys - set(catalog))
        extra = sorted(set(catalog) - ref_keys)
        for key in missing:
            findings.append(f"{code}.json: missing key {key!r} (present in {reference_code}.json)")
        for key in extra:
            findings.append(f"{code}.json: extra key {key!r} (not in {reference_code}.json)")

    all_keys = sorted(ref_keys | {k for c in catalogs.values() for k in c})
    for key in all_keys:
        values = {code: cat[key] for code, cat in catalogs.items() if key in cat}
        if len(values) < 2:
            continue
        expected = placeholders(next(iter(values.values())))
        for code, value in values.items():
            actual = placeholders(value)
            if actual != expected:
                findings.append(
                    f"{code}.json: key {key!r} placeholders {sorted(actual)} != {sorted(expected)}"
                )

    plural_bases: dict[str, dict[str, set[str]]] = {}
    for code, catalog in catalogs.items():
        for key in catalog:
            match = PLURAL_RE.match(key)
            if not match:
                continue
            base, category = match.group(1), match.group(2)
            plural_bases.setdefault(base, {}).setdefault(code, set()).add(category)
    # A lone `.other` key (e.g. drawer.category.other) is a normal key, not a
    # plural family — require at least one true plural form (.one/.few/.many...)
    # somewhere before enforcing family completeness.
    plural_bases = {
        base: by_locale for base, by_locale in plural_bases.items()
        if any(cat & {"zero", "one", "two", "few", "many"} for cat in by_locale.values())
    }
    for base, by_locale in plural_bases.items():
        for code in catalogs:
            categories = by_locale.get(code, set())
            if not categories:
                findings.append(f"{code}.json: missing plural family for {base!r}")
                continue
            if "other" not in categories:
                findings.append(f"{code}.json: plural family {base!r} has no .other fallback")
            if "one" not in categories:
                findings.append(f"{code}.json: plural family {base!r} has no .one form")

    if html_files is not None:
        file_list = html_files
    elif locales_dir.resolve() == LOCALES_DIR.resolve():
        file_list = HTML_FILES
    else:
        file_list = []
    for html_path in file_list:
        if not html_path.is_file():
            continue
        try:
            text = html_path.read_text(encoding="utf-8")
        except OSError as exc:
            findings.append(f"{html_path.name}: cannot read: {exc}")
            continue
        for key in sorted(set(ATTR_RE.findall(text))):
            if key not in reference:
                findings.append(f"{html_path.name}: data-i18n key {key!r} not found in catalogs")
    return findings


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    locales_dir = Path(args[0]) if args else LOCALES_DIR
    findings = check_locales_dir(locales_dir)
    if findings:
        print(f"FAIL: {len(findings)} i18n finding(s)")
        for item in findings:
            print(f"  - {item}")
        return 1
    print("OK: i18n catalogs and data-i18n references are consistent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
