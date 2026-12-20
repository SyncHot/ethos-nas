#!/usr/bin/env python3
"""Static guard — card-grid shell variant (#152).

The rule (issue #152, docs/app-ui.md): below the mobile breakpoint apps can
render as a card grid instead of floating windows. The variant lives in
`frontend/static/core/shell-variant.js`, is persisted per device, and must not
regress the desktop window manager. App-UI hard rules apply to the new code:
no `<style>` injection, no hardcoded colours — tokens only.

No server needed.

Run:  .venv/bin/python tests/test_card_shell.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "frontend" / "static"

WM = STATIC / "core" / "window-manager.js"
SV = STATIC / "core" / "shell-variant.js"
CSS = STATIC / "css" / "ethos-ui.css"
SETTINGS = STATIC / "apps" / "settings.js"

failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        failures.append(msg)


wm = WM.read_text(encoding="utf-8")
sv = SV.read_text(encoding="utf-8")
css = CSS.read_text(encoding="utf-8")
settings = SETTINGS.read_text(encoding="utf-8")

# 1. window-manager delegates to the card shell inside openApp().
check("from './shell-variant.js'" in wm, "window-manager.js must import core/shell-variant.js")
openapp_idx = wm.find("export function openApp(appId, renderFn) {")
check(openapp_idx != -1, "openApp() not found in window-manager.js")
branch = wm[openapp_idx : openapp_idx + 600] if openapp_idx != -1 else ""
check(
    "isCardShellActive()" in branch and ("openCard(" in branch or "_openAsCard" in branch),
    "openApp() must branch to the card shell when it is active",
)
check(
    "function _openAsCard" in wm and "openCard(" in wm,
    "window-manager.js must render apps through openCard() from shell-variant.js",
)

# 2. shell-variant.js: persistence + breakpoint, no style injection, no colours.
check("localStorage" in sv, "shell-variant.js must persist the variant (localStorage)")
check("max-width: 768px" in sv, "shell-variant.js must use the 768 px mobile breakpoint")
check("<style" not in sv, "shell-variant.js must not inject <style> (app-ui hard rule)")
check(not re.search(r"#[0-9a-fA-F]{3,8}\b", sv), "shell-variant.js must not hardcode colours (app-ui hard rule)")
check(
    "style." not in sv.replace("style-src", ""),
    "shell-variant.js should not set inline styles — visuals live in ethos-ui.css",
)

# 3. CSS: card shell styles exist, tokens only, reduced-motion + touch targets.
check(".shell-cards" in css and ".shell-card" in css, "ethos-ui.css must define .shell-cards/.shell-card styles")
_marker = "Card shell variant (issue 152 / F-15)"
# Bound the slice at the next section comment: later sections (e.g. the TOTP
# QR plate, #188) legitimately hardcode #fff for scanner contrast and are not
# part of the card-shell token rule.
_section_end = css.find("/* TOTP enrollment QR", css.find(_marker)) if _marker in css else -1
if _marker in css:
    _end = _section_end if _section_end != -1 else len(css)
    card_css = css[css.find(_marker) : _end]
else:
    card_css = ""
check(card_css != "", "ethos-ui.css card-shell section not found")
if card_css:
    check(
        not re.search(r"#[0-9a-fA-F]{3,8}\b", card_css),
        "card-shell CSS must use var(--*) tokens only (no hardcoded colours)",
    )
    check(
        "var(--surface-0)" in card_css and "var(--ui-border)" in card_css,
        "card-shell CSS must use surface/border tokens",
    )
    check(
        "prefers-reduced-motion" in card_css and ".shell-card" in card_css,
        "card-shell CSS must honour prefers-reduced-motion",
    )
    mobile_idx = card_css.find("@media (max-width: 768px)")
    check(mobile_idx != -1 and "44px" in card_css[mobile_idx:], "card-shell CSS must give phones ≥44 px touch targets")

# 4. Settings → Appearance exposes the persisted toggle with testids.
check("setShellVariant" in settings and "getShellVariant" in settings, "settings.js must wire the shell-variant toggle")
check(
    "data-shell-variant=" in settings and "shell-variant-" in settings,
    "settings.js toggle needs data-testid/data attributes for guards and a11y",
)

if failures:
    print("FAIL — mobile shell guard (#152):")
    for f in failures:
        print(f"  ✗ {f}")
    sys.exit(1)

print("OK — card-grid shell variant guard (#152) passed")
