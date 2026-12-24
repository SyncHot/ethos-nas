#!/usr/bin/env python3
"""Static guard — package card actions come from one renderer (#407).

The Available cards, the Updates rows and the Installed table must not carry
copied copies of the install/update/uninstall conditionals: `_pkgActions`
builds the action set for every tab, and the Updates tab passes
`withUninstall` so an update row also offers Uninstall next to Update.

No server needed.

Run:  .venv/bin/python tests/test_packages_updates_actions.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES_JS = ROOT / "frontend" / "static" / "apps" / "packages.js"


def _function_source(name: str) -> str:
    """Body of a top-level `function name(...) { ... }` (brace matching)."""
    src = PACKAGES_JS.read_text(encoding="utf-8")
    start = re.search(rf"^function {name}\(", src, re.M)
    if not start:
        return ""
    depth = 0
    for i in range(start.end() - 1, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start.start() : i + 1]
    return ""


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if ok is False and detail else ""))
        if not ok:
            failures.append(name)

    src = PACKAGES_JS.read_text(encoding="utf-8")

    # 1. The shared renderer exists and both card tabs use it.
    check("_pkgActions defined", "function _pkgActions(" in src)
    card = _function_source("_card")
    updates = _function_source("_renderUpdates")
    installed = _function_source("_installedRow")
    check("Available cards render via _pkgActions", "_pkgActions(pkg)" in card)
    check("Updates rows render via _pkgActions", "_pkgActions(pkg, { withUninstall: true })" in updates)

    # 2. The Updates tab wires the uninstall handler (same as the other tabs).
    check(
        "Updates tab wires [data-uninstall]",
        "[data-uninstall]" in updates and "_uninstall(btn.dataset.uninstall)" in updates,
    )

    # 3. No copied action conditionals: each action attribute is templated in
    #    exactly one builder function.
    for attr, builder in (
        ("data-install=", "_pkgActions"),
        ("data-update=", "_updateBtn"),
        ("data-uninstall=", "_uninstallBtn"),
    ):
        count = src.count(f'{attr}"${{escapeAttr(')
        check(f"{attr} templated once (in {builder})", count == 1, f"found {count}")

    # 4. The Installed table reuses the shared button builders too.
    check(
        "Installed row uses _uninstallBtn/_updateBtn",
        "_uninstallBtn(pkg, 'pkg')" in installed and "_updateBtn(pkg," in installed,
    )

    print(f"\n{'all checks passed' if not failures else 'FAILURES: ' + '; '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
