#!/usr/bin/env python3
"""Static guard for #213 (#30a) — delegate() helper + documented globals.

Rules (issue ethos-nas#213, parent #30):
- `frontend/static/core/delegate.js` exists and exports the
  delegate(root, type, selector, map) helper;
- `frontend/static/core/globals.js` exists and documents the intentional
  window.* globals — every documented name must actually be assigned in the
  frontend (drift check), removed bridges must not linger, and every real
  `window.*` assignment must be documented (reverse drift check, #215);
- no inline `onclick=` string handlers remain in `frontend/index.html` or
  `core/registry.js`; desktop icons declare data-action instead;
- app.js wires the converted index.html handlers through delegated listeners.

No server needed.

Run: .venv/bin/python tests/test_delegate_globals.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "frontend" / "static"

DELEGATE_JS = "frontend/static/core/delegate.js"
GLOBALS_JS = "frontend/static/core/globals.js"
REGISTRY_JS = "frontend/static/core/registry.js"
APP_JS = "frontend/static/app.js"
INDEX_HTML = "frontend/index.html"

failures = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def _static_js_sources():
    """All non-vendor JS sources that may assign window.* globals."""
    out = []
    for p in sorted(STATIC.rglob("*.js")):
        if "vendor" in p.parts or "node_modules" in p.parts:
            continue
        out.append((str(p.relative_to(ROOT)), p.read_text(encoding="utf-8")))
    return out


def main():
    print("delegate() helper (#213)")
    check(f"{DELEGATE_JS} exists", (ROOT / DELEGATE_JS).is_file())
    if (ROOT / DELEGATE_JS).is_file():
        src = _read(DELEGATE_JS)
        check("delegate.js exports delegate()", "export function delegate(" in src)
        check("delegate.js delegates via closest()", ".closest(" in src)
        check("delegate.js attaches via addEventListener", "addEventListener" in src)
        check("delegate.js returns a detach function", "removeEventListener" in src)
        # #212: per-event-type action attributes (data-dblclick-action, …)
        # resolve before the generic data-action so one element can carry a
        # different action per event type.
        check("delegate.js resolves data-<type>-action first", "data-' + type + '-action'" in src)

    print()
    print("documented intentional globals")
    check(f"{GLOBALS_JS} exists", (ROOT / GLOBALS_JS).is_file())
    documented = []
    if (ROOT / GLOBALS_JS).is_file():
        gsrc = _read(GLOBALS_JS)
        check("globals.js exports INTENTIONAL_GLOBALS", "export const INTENTIONAL_GLOBALS" in gsrc)
        check("INTENTIONAL_GLOBALS is frozen", "Object.freeze(" in gsrc)
        documented = re.findall(r"^\s{4}([A-Za-z_$][\w$]*):\s*\{", gsrc, re.MULTILINE)
        check("globals.js documents at least the boot/bridge globals", len(documented) >= 4, str(documented))
        # Drift check: every documented name must really be assigned somewhere.
        sources = _static_js_sources() + [(INDEX_HTML, _read(INDEX_HTML))]
        for name in documented:
            pat = re.compile(r"window\." + re.escape(name) + r"\s*=")
            where = [rel for rel, text in sources if pat.search(text)]
            check(f"documented global window.{name} is assigned", bool(where), ", ".join(where[:3]))
        # Bridges removed by #213 must not come back as documented globals.
        check("removed bridge _showDesktopCtx is not documented", "_showDesktopCtx" not in documented)
        # Reverse drift check (#215, P3-03 final slice): every *real*
        # window.* assignment in the frontend must be a documented
        # intentional global. This keeps the #30 AC#1 invariant (grep count
        # below ~30, everything documented) from regressing: a new global
        # needs an entry with owner + reason before it can land.
        assign_pat = re.compile(r"window\.([A-Za-z_$][\w$]*)\s*=[^=]")
        undocumented = []
        for rel, text in sources:
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*"):
                    continue  # comment lines (policy text, examples)
                for m in assign_pat.finditer(line):
                    if m.group(1) not in documented:
                        undocumented.append(f"{rel}: window.{m.group(1)}")
        check(
            "every window.* assignment is a documented global (#215)",
            not undocumented,
            "; ".join(sorted(set(undocumented))[:6]),
        )

    print()
    print("no inline onclick= in index.html / registry.js")
    # Inline *string* handlers are `onclick="…"` attributes (quoted value).
    # Direct DOM property assignments (`el.onclick = fn`) are not inline
    # handlers and stay allowed.
    inline_attr = re.compile(r"""onclick\s*=\s*["'`]""")
    for rel in (INDEX_HTML, REGISTRY_JS):
        src = _read(rel)
        hits = inline_attr.findall(src)
        check(f"no inline onclick= in {rel}", not hits, f"{len(hits)} occurrence(s)")
    reg = _read(REGISTRY_JS)
    check(
        'registry.js icons declare data-action="desktop-icon"',
        reg.count('data-action="desktop-icon"') >= 2,
        str(reg.count('data-action="desktop-icon"')),
    )
    # #467: desktop icons are keyboard-reachable (role=button + tabindex) and
    # the shell carries a skip link.
    check(
        'registry.js icons declare role="button" tabindex="0"',
        reg.count('role="button" tabindex="0"') >= 2,
        str(reg.count('role="button" tabindex="0"')),
    )
    check("registry.js has a delegated keydown for desktop-icon", "'keydown', '[data-action=\"desktop-icon\"]'" in reg)
    idx_src = _read(INDEX_HTML)
    check("index.html has a skip link", 'class="skip-link"' in idx_src and 'href="#desktopIcons"' in idx_src)
    check("registry.js has no inline oncontextmenu=", "oncontextmenu=" not in reg)

    print()
    print("delegated wiring")
    app = _read(APP_JS)
    check("app.js imports the delegate helper", "from './core/delegate.js'" in app)
    check("registry.js imports the delegate helper", "from './delegate.js'" in reg)
    check('app.js wires data-action="toggle-theme"', 'data-action="toggle-theme"' in app or "'toggle-theme'" in app)
    check('app.js wires data-action="toggle-password-visibility"', "toggle-password-visibility" in app)
    check("app.js no longer exposes window._showDesktopCtx", "window._showDesktopCtx" not in app)
    idx = _read(INDEX_HTML)
    check("index.html theme toggle uses data-action", 'data-action="toggle-theme"' in idx)
    check("index.html password eye uses data-action", 'data-action="toggle-password-visibility"' in idx)

    print()
    print("files.js delegation (#212)")
    files_js = _read("frontend/static/apps/files.js")
    # Inline *string* handlers are `on…="…"` attributes; direct DOM property
    # assignments (`el.onclick = fn`) are not inline handlers and stay allowed.
    inline_any = re.compile(
        r"""\son(?:click|dblclick|contextmenu|input|change|keydown|keyup|blur|focus|submit)\s*=\s*["'`]"""
    )
    hits = inline_any.findall(files_js)
    check("no inline on*= string handlers in apps/files.js", not hits, f"{len(hits)} occurrence(s)")
    check("files.js imports the delegate helper", "from '../core/delegate.js'" in files_js)
    check("files.js wires delegated actions per window", "_fmWireActions(" in files_js)
    fm_window = re.compile(r"window\.fm[A-Za-z_$][\w$]*\s*=")
    fw_hits = fm_window.findall(files_js)
    check("no window.fm* assignments remain in files.js", not fw_hits, f"{len(fw_hits)} occurrence(s)")
    app_src = _read(APP_JS)
    for name in ("fmNavigateTo", "fmOpenTrash", "fmEmptyTrash", "fmTrashPaths", "fmCloseVideoPlayer"):
        check(f"app.js re-exposes window.{name} (#212 bridge)", f"window.{name} =" in app_src)

    print()
    if failures:
        print(f"{len(failures)} delegate/globals check(s) failed")
        return 1
    print("All delegate/globals checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
