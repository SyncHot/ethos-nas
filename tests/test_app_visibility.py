#!/usr/bin/env python3
"""Guard — admin-only apps stay hidden from non-admins in the app drawer.

Static check of `frontend/static/core/registry.js`: every app whose backend is
admin-only must be listed in `APP_MIN_ROLE` with `'admin'`, and the drawer must
filter through `isAppVisible`. Regression guard for #89 (Cron was missing and
non-admins hit a dead 403 window).

Run:  .venv/bin/python tests/test_app_visibility.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "frontend" / "static" / "core" / "registry.js"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    text = REGISTRY.read_text(encoding="utf-8")

    m = re.search(r"const APP_MIN_ROLE\s*=\s*\{([^}]*)\}", text)
    check("APP_MIN_ROLE map present in registry.js", m is not None)
    if not m:
        print(f"\n{len(FAILURES)} failure(s)")
        return 1

    body = m.group(1)
    admin_apps = {key.strip().strip("'\"") for key in re.findall(r"([A-Za-z_][\w-]*)\s*:\s*'admin'", body)}

    # Every app whose backend router is admin-only (verify by grepping the
    # router for `dependencies=[Depends(require_admin)]` or per-route guards).
    expected = {"security", "terminal", "processes", "cron", "audit", "services"}
    missing = expected - admin_apps
    check(
        "admin-only apps listed in APP_MIN_ROLE (security, terminal, processes, cron, audit, services)",
        not missing,
        f"missing: {sorted(missing)}",
    )

    # The drawer and the app map must both filter through isAppVisible.
    check(
        "getRegistry filters via isAppVisible",
        "if (isAppVisible(id))" in text,
    )
    check(
        "drawer list filters via isAppVisible",
        ".filter(isAppVisible)" in text,
    )

    # openApp guard in app.js (second layer: even a direct call is refused).
    app_js = (ROOT / "frontend" / "static" / "app.js").read_text(encoding="utf-8")
    check(
        "app.js openApp() refuses invisible apps",
        re.search(r"if \(!isAppVisible\(appId\)\)", app_js) is not None,
    )

    print(f"\n{'ALL PASS' if not FAILURES else str(len(FAILURES)) + ' FAILURE(S)':^20}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
