#!/usr/bin/env python3
"""Regression test for Files toolbar accessibility (issue #978).

Ensures every icon-only toolbar button has an accessible name via aria-label
and toggle buttons expose state via aria-pressed.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES_JS = ROOT / "frontend" / "static" / "apps" / "files.js"

def main():
    src = FILES_JS.read_text()
    failures = []

    # Buttons that must have aria-label (mirrors title)
    # Map of identifier -> attribute to search for
    required = [
        ("data-action=\"fm-toggle-sidebar\"", "Toggle sidebar"),
        ("data-testid=\"fm-upload-btn\"", "Upload files"),
        ("data-testid=\"fm-upload-folder-btn\"", "Upload folder"),
        ("data-testid=\"fm-new-folder-btn\"", "New folder"),
        ("data-testid=\"fm-copy-btn\"", "Copy selected items"),
        ("data-testid=\"fm-cut-btn\"", "Cut selected items"),
        ("data-testid=\"fm-paste-btn\"", "Paste from clipboard"),
        ("data-testid=\"fm-zip-btn\"", "Download selected as ZIP archive"),
        ("data-testid=\"fm-refresh-btn\"", "Refresh file list"),
        ("data-testid=\"fm-toggle-hidden\"", "hidden files"),
        ("data-testid=\"fm-density-btn\"", "Density: compact"),
        ("data-testid=\"fm-sort-btn\"", "Sort by: Name"),
        ("data-testid=\"fm-star-btn\"", "Star / unstar this folder"),
    ]

    for attr, label_fragment in required:
        pattern = rf'<button[^>]*{attr}[^>]*>'
        m = re.search(pattern, src)
        if not m:
            failures.append(f"Button with {attr} not found")
            continue
        tag = m.group(0)
        if 'aria-label=' not in tag:
            failures.append(f"Button {attr} missing aria-label")
        if 'hidden files' in label_fragment:
            # toggle-hidden needs aria-pressed
            if 'aria-pressed=' not in tag:
                failures.append(f"Button {attr} missing aria-pressed")

    # View mode segmented buttons need aria-label and aria-pressed
    for mode in ["grid", "list"]:
        testid = f"fm-view-{mode}"
        pattern = rf'<button[^>]*data-testid="{testid}"[^>]*>'
        m = re.search(pattern, src)
        if not m:
            failures.append(f"Button {testid} not found")
            continue
        tag = m.group(0)
        if 'aria-label=' not in tag:
            failures.append(f"Button {testid} missing aria-label")
        if 'aria-pressed=' not in tag:
            failures.append(f"Button {testid} missing aria-pressed")

    if failures:
        print("FAILURES:")
        for f in failures:
            print(f"  - {f}")
        sys.exit(1)
    else:
        print("All Files toolbar accessibility checks passed")
        sys.exit(0)

if __name__ == "__main__":
    sys.exit(main())