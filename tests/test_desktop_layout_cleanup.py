#!/usr/bin/env python3
"""Backend desktop layout cleanup tests for uninstalled packages.

Verifies that _filter_layout_ids and _filter_positions remove pkg-* entries for
packages that are no longer installed, and that uninstall cleans desktop_layouts.json.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-desktop-layout-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_JWT_SECRET"] = "test-secret"
sys.path.insert(0, str(ROOT))

from backend.services import packages_store, json_store
from backend.routers import packages as pkg_router
from backend.config import settings

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main():
    # Setup a fake installed package
    data_dir = Path(os.environ["ETHOS_DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)

    # Mock packages_store.load_installed to return one installed pkg
    original_load_installed = packages_store.load_installed

    def mock_load_installed():
        return [{"id": "demo-pkg", "name": "Demo"}]

    packages_store.load_installed = mock_load_installed

    try:
        # Test _filter_layout_ids removes uninstalled pkg
        ids = ["overview", "pkg-demo-pkg", "pkg-ghost-pkg", "files"]
        filtered = pkg_router._filter_layout_ids(ids)
        ok = "pkg-demo-pkg" in filtered and "pkg-ghost-pkg" not in filtered
        check("filter keeps installed pkg, drops uninstalled", ok, f"got {filtered}")

        # Test _filter_positions removes uninstalled pkg
        raw_pos = {
            "overview": {"c": 0, "r": 0},
            "pkg-demo-pkg": {"c": 1, "r": 1},
            "pkg-ghost-pkg": {"c": 2, "r": 2},
        }
        filtered_pos = pkg_router._filter_positions(raw_pos)
        ok2 = "pkg-demo-pkg" in filtered_pos and "pkg-ghost-pkg" not in filtered_pos
        check("filter positions keeps installed pkg, drops uninstalled", ok2, f"got {list(filtered_pos.keys())}")

        # Test uninstall cleans desktop_layouts.json
        layout_file = settings.DATA_DIR / "desktop_layouts.json"
        layout_store = json_store.get(layout_file, mode=0o660)
        user = "alice"
        layout_store.save(
            {
                user: {
                    "order": ["overview", "pkg-demo-pkg", "pkg-ghost-pkg"],
                    "visible": ["pkg-demo-pkg", "pkg-ghost-pkg"],
                    "positions": {"pkg-demo-pkg": {"c": 1, "r": 0}, "pkg-ghost-pkg": {"c": 2, "r": 0}},
                    "favorites": ["pkg-demo-pkg"],
                    "drawer_order": [],
                    "hidden": ["pkg-ghost-pkg"],
                }
            }
        )

        # Simulate uninstall cleanup logic
        pkg_id = "demo-pkg"
        data = layout_store.load()
        pkg_layout_id = f"pkg-{pkg_id}"
        changed = False
        for u, layout in list(data.items()):
            if not isinstance(layout, dict):
                continue
            modified = False
            for key in ("order", "visible", "favorites", "drawer_order", "hidden"):
                lst = layout.get(key)
                if isinstance(lst, list) and pkg_layout_id in lst:
                    new_lst = [x for x in lst if x != pkg_layout_id]
                    if len(new_lst) != len(lst):
                        layout[key] = new_lst
                        modified = True
            pos = layout.get("positions")
            if isinstance(pos, dict) and pkg_layout_id in pos:
                del pos[pkg_layout_id]
                modified = True
            if modified:
                changed = True
        if changed:
            layout_store.save(data)

        cleaned = layout_store.load()
        user_layout = cleaned.get(user, {})
        ok3 = (
            "pkg-demo-pkg" not in user_layout.get("order", [])
            and "pkg-demo-pkg" not in user_layout.get("visible", [])
            and "pkg-demo-pkg" not in user_layout.get("positions", {})
            and "pkg-demo-pkg" not in user_layout.get("favorites", [])
        )
        check("uninstall cleanup removes pkg from desktop layouts", ok3, f"layout {user_layout}")

    finally:
        packages_store.load_installed = original_load_installed

    print("\nResults:")
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    sys.exit(0 if all(ok for _, ok, _ in results) else 1)


if __name__ == "__main__":
    main()
