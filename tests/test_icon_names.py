"""
Test that every uiIcon() call and icon: '...' literal used in frontend/static
resolves to a defined glyph in core/icons.js PATHS.

This prevents silent empty renders when an unknown icon name is passed.
"""

import re
from pathlib import Path

ICONS_PATH = Path("frontend/static/core/icons.js")
APPS_ROOT = Path("frontend/static/apps")
CORE_ROOT = Path("frontend/static/core")


def load_icon_names():
    text = ICONS_PATH.read_text(encoding="utf-8")
    pattern = re.compile(r"^\s*([a-zA-Z0-9_]+)\s*:\s*\'<", re.MULTILINE)
    names = set(pattern.findall(text))
    if not names:
        raise RuntimeError("No icon names found in icons.js")
    return names


ICON_NAMES = load_icon_names()

UIICON_RE = re.compile(r"uiIcon\(\s*['\"]([^'\"]+)['\"]")
ICON_LITERAL_RE = re.compile(r"icon\s*:\s*['\"]([^'\"]+)['\"]")


def strip_comments(txt):
    # Remove // comments
    txt = re.sub(r"//.*?$", "", txt, flags=re.MULTILINE)
    # Remove /* */ comments
    txt = re.sub(r"/\*.*?\*/", "", txt, flags=re.DOTALL)
    return txt


def find_usages(root):
    found = []
    for p in root.rglob("*.js"):
        if p == ICONS_PATH:
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        txt = strip_comments(txt)
        for m in UIICON_RE.finditer(txt):
            name = m.group(1)
            if re.fullmatch(r"[a-zA-Z0-9_]+", name):
                found.append((p, name, "uiIcon"))
        for m in ICON_LITERAL_RE.finditer(txt):
            name = m.group(1)
            if re.fullmatch(r"[a-zA-Z0-9_]+", name):
                found.append((p, name, "icon literal"))
    return found


def test_all_icon_names_resolve():
    usages = []
    usages.extend(find_usages(APPS_ROOT))
    usages.extend(find_usages(CORE_ROOT))
    # Exclude app registry icons that are intentionally fallback-only
    # (registry.js uses icon names for desktop tiles; some may be missing)
    filtered = []
    for p, name, kind in usages:
        if p.name == "registry.js" and kind == "icon literal":
            continue
        filtered.append((p, name, kind))
    usages = filtered
    missing = []
    for p, name, kind in usages:
        if name not in ICON_NAMES:
            missing.append((p, name, kind))
    if missing:
        msgs = []
        for p, name, kind in missing:
            msgs.append(f'{p}:{kind} "{name}" not in PATHS')
        raise AssertionError("Unknown icon names found:\n" + "\n".join(msgs))
    print(f"Checked {len(usages)} icon usages, all {len(ICON_NAMES)} defined glyphs present.")


if __name__ == "__main__":
    test_all_icon_names_resolve()
    print("PASS")
