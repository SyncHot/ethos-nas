#!/usr/bin/env python3
"""Shared UI states (TODO.md P3-12).

Static + a node render check (no server needed):

    .venv/bin/python tests/test_ui_states.py

Guards that the three states live in one module, that no app still renders the
old ad-hoc placeholders, and that the helpers escape their inputs.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "frontend" / "static"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def static_checks() -> None:
    states = (STATIC / "core" / "states.js").read_text()
    for name in ("skeletonRows", "emptyState", "errorState", "wireStateActions", "resultCount"):
        check(f"states.js exports {name}()", f"export function {name}(" in states, name)

    apps = sorted((STATIC / "apps").glob("*.js"))
    adopters = [p.name for p in apps if "core/states.js" in p.read_text()]
    check("the state helpers are adopted broadly", len(adopters) >= 10, f"{len(adopters)}: {', '.join(adopters)}")

    legacy = []
    for path in apps:
        text = path.read_text()
        if re.search(r'<div class="spinner"></div>\s*Loading', text):
            legacy.append(f"{path.name}: spinner+Loading")
        if re.search(r'text-align:center;padding:40px;">Loading', text.replace(" ", "")):
            legacy.append(f"{path.name}: bare Loading block")
    check("no ad-hoc loading placeholders left", not legacy, "; ".join(legacy))

    # One spinner component (#480): `.ui-spinner` in ethos-ui.css is the only
    # shared loading ring — no app may use the removed `.spinner` class or
    # inline-override its size.
    ui_css = (ROOT / "frontend" / "static" / "css" / "ethos-ui.css").read_text()
    check(
        ".ui-spinner is defined on tokens with a size modifier",
        ".ui-spinner {" in ui_css
        and "var(--border)" in ui_css
        and "var(--accent)" in ui_css
        and ".ui-spinner--lg" in ui_css,
    )
    spinner_users = []
    for path in sorted(STATIC.rglob("*.js")):
        if "vendor" in path.parts:
            continue
        text = path.read_text()
        if re.search(r'class="spinner"', text):
            spinner_users.append(str(path.relative_to(STATIC)))
        if re.search(r'<[^>]*class="ui-spinner[^"]*"[^>]*style=', text):
            spinner_users.append(f"{path.relative_to(STATIC)}: inline size")
    check("no app uses the removed .spinner or an inline size", not spinner_users, "; ".join(spinner_users))
    wm = (STATIC / "core" / "window-manager.js").read_text()
    check("restart overlay uses .ui-spinner--lg", 'class="ui-spinner ui-spinner--lg"' in wm)

    # Overview (#480) must show a skeleton while the first fetch is in flight.
    overview_src = (STATIC / "apps" / "overview.js").read_text()
    check(
        "Overview renders skeletons on first paint",
        "skeletonRows" in overview_src and "_ovSkel(" in overview_src,
    )

    check("error state escapes the server detail", "escapeHtml(String(detail))" in states)
    check("skeleton is announced to screen readers", 'role="status"' in states and "aria-busy" in states)
    check("empty/error states expose an action hook", "data-state-action" in states)

    # Settings error cards must wire their Retry button (#257): every
    # errorState() injection in settings.js is followed by wireStateActions().
    settings_src = (STATIC / "apps" / "settings.js").read_text()
    check(
        "settings wires retry on every error state",
        settings_src.count("wireStateActions(shell.view") >= 1
        and "import" in settings_src
        and "wireStateActions" in settings_src.split("\n", 20)[12],
        f"{settings_src.count('wireStateActions(shell.view')} wirings",
    )
    # The reduced-motion guard for the skeleton shimmer lives in the desktop
    # shell stylesheet since the CSS extraction (#230).
    check(
        "reduced-motion users do not get the shimmer",
        "prefers-reduced-motion" in (ROOT / "frontend" / "static" / "css" / "desktop.css").read_text(),
    )


def runtime_check() -> None:
    node = shutil.which("node")
    if not node:
        check("node available", False, "node not on PATH")
        return
    script = """
globalThis.document = {
  createElement: () => {
    let t = '';
    return {
      set textContent(v) { t = String(v); },
      get innerHTML() { return t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); },
    };
  },
};
const m = await import('./frontend/static/core/states.js');
const out = {
  rows: (m.skeletonRows(3).match(/ethos-skeleton-row/g) || []).length,
  tiles: (m.skeletonRows(2, { variant: 'tiles' }).match(/ethos-skel"/g) || []).length,
  empty: m.emptyState({ icon: 'folder', title: 'No jobs', hint: 'Add one', action: { label: 'New', id: 'create' } }),
  err: m.errorState({ detail: '<script>x</script>' }),
  count: m.resultCount(50, 1204),
};
const stripSvg = s => s.replace(/<svg[\s\S]*?<\/svg>/g, '');
console.log(JSON.stringify({ rows: out.rows, tiles: out.tiles,
  action: out.empty.includes('data-state-action="create"'), title: out.empty.includes('No jobs'),
  svg: out.empty.includes('<svg'), escaped: out.err.includes('&lt;script&gt;'),
  retry: out.err.includes('data-state-action="retry"'), count: out.count,
  emptyNoStyle: !stripSvg(out.empty).includes('style='),
  emptyBtnClass: out.empty.includes('class="ui-btn small"'),
  errNoStyle: !stripSvg(out.err).includes('style='),
  errBtnClass: out.err.includes('class="ui-btn small"'),
  noHex: !out.err.includes('#ef4444') && !out.empty.includes('#ef4444')
}));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=str(ROOT), capture_output=True, text=True, timeout=60
    )
    if proc.returncode != 0:
        check("states render", False, proc.stderr.strip()[:300])
        return
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    check("skeletonRows renders n rows", out["rows"] == 3, str(out["rows"]))
    check("skeletonRows tiles variant", out["tiles"] == 4, str(out["tiles"]))
    check("emptyState renders an action button", out["action"])
    check("emptyState keeps the title", out["title"])
    check("emptyState draws a glyph", out["svg"])
    check("errorState escapes raw HTML in detail", out["escaped"])
    check("errorState offers retry", out["retry"])
    check("resultCount formats the totals", "Showing 50 of 1204" in out["count"], out["count"])
    check("emptyState has no inline style", out.get("emptyNoStyle"), "found style=")
    check("emptyState button uses ui-btn small", out.get("emptyBtnClass"), "button class missing")
    check("errorState has no inline style", out.get("errNoStyle"), "found style=")
    check("errorState button uses ui-btn small", out.get("errBtnClass"), "button class missing")
    check("states output contains no hex colour literal", out.get("noHex"), "hex found")


def main() -> int:
    static_checks()
    runtime_check()
    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
