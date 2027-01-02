#!/usr/bin/env python3
"""Static guard — one window shell for every core desktop app.

The rule (AGENTS.md → App windows, `.github/instructions/app-ui.instructions.md`,
`docs/app-ui.md`): every app is built with `mountShell()` from
`frontend/static/core/ui-shell.js` and the `.ui-*` classes in
`frontend/static/css/ethos-ui.css`, matching the native package windows. Apps
must not inject `<style>`, hardcode colours, or use the legacy
`glass-card`/`app-tab` blocks.

`PENDING` is the migration allowlist: files listed there are still on the old
layout. It only ever shrinks — the test fails if an entry disappears or a new
app ships without the shell.

No server needed.

Run:  .venv/bin/python tests/test_app_ui.py
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "frontend" / "static"
APPS = STATIC / "apps"

CSS = "frontend/static/css/ethos-ui.css"
SHELL = "frontend/static/core/ui-shell.js"
INDEX_HTML = "frontend/index.html"
REGISTRY_JS = "frontend/static/core/registry.js"
APP_ICONS_JS = "frontend/static/core/app-icons.js"
INSTRUCTIONS = ".github/instructions/app-ui.instructions.md"
AGENTS = "AGENTS.md"
DOC = "docs/app-ui.md"
SKILL = ".github/skills/app-ui/SKILL.md"

# Apps that must already use the shell.
SHELL_APPS = {
    "settings.js": "rail",
    "storage.js": "rail",
    "network.js": "single",
    "access-control.js": "rail",
    "packages.js": "rail",
    "logs.js": "rail",
    "audit.js": "single",
    "overview.js": "single",
    "processes.js": "single",
    "services.js": "single",
    "smart.js": "single",
    "cron.js": "single",
    "search.js": "single",
    "share-links.js": "single",
    "sharing.js": "rail",
    "podcast.js": "single",
    "migration_assistant.js": "single",
    "sync_client.js": "single",
    "endpoint_backup.js": "single",
    "cloud_sync.js": "single",
    "cert_manager.js": "single",
    "fim.js": "single",
    "gallery_import.js": "single",
    "health_report.js": "single",
    "security-advisor.js": "single",
    "sftp.js": "single",
    "snmp.js": "single",
    "watch_rules.js": "single",
}

# Migration allowlist (TODO.md P3-15). Empty as of 2026-11-15: every core app
# uses the shell; Files/Terminal are documented layout exceptions (the Login
# overlay lives in index.html, not an app module — dead login.js removed in #92).
PENDING: set[str] = {"gallery_import.js", "health_report.js", "sftp.js", "snmp.js"}

# Documented layout exceptions — tokens only, never the rail.
LAYOUT_EXCEPTIONS = {"files.js", "terminal.js", "app-drawer.js", "fm-controls.js"}

SETTINGS_SECTIONS = (
    "system",
    "users",
    "appearance",
    "language",
    "about",
)
SETTINGS_TESTIDS = (
    "core-update-card",
    "core-update-status",
    "core-update-check",
    "core-update-apply",
    "settings-system-card",
    "settings-os-image-card",
    "settings-os-image-status",
    "settings-os-image-check",
    "settings-os-image-download",
    "settings-os-image-install",
    "settings-os-image-reboot",
    "settings-os-status",
    "settings-os-check",
    "settings-os-repair",
    "settings-os-repair-note",
    "settings-os-apply",
    "settings-os-table",
    "settings-os-reboot",
    "apk-link-moments",
    "apk-link-video",
    "music-pwa-link",
    "settings-users-add",
    "settings-users-refresh",
    "settings-users-table",
    "settings-users-helper-note",
)

HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{3,8}\b")
RAW_COLOUR = re.compile(r"color\s*:\s*(?:#|white\b|black\b)", re.IGNORECASE)
INLINE_STYLE = re.compile(r"<style[\s>]|createElement\(['\"]style['\"]\)")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    # ── 1. Foundation files ────────────────────────────────────────────────
    css_path = ROOT / CSS
    shell_path = ROOT / SHELL
    check("shared stylesheet exists", css_path.is_file(), CSS)
    check("shared shell helper exists", shell_path.is_file(), SHELL)
    if not (css_path.is_file() and shell_path.is_file()):
        return 1

    css = _read(CSS)
    shell = _read(SHELL)
    index_html = _read(INDEX_HTML)

    check("index.html links the app shell stylesheet", "/static/css/ethos-ui.css" in index_html)
    # Regression guard (#492): every page that loads desktop.css or ethos-ui.css
    # must also load tokens.css BEFORE them — those sheets consume
    # var(--ui-radius-*), var(--font-*) and var(--space-*) which only tokens.css
    # defines (desktop.css mirrors the colour tokens verbatim per #86, but not
    # the radius/typography/spacing scales). An unresolved var() drops
    # border-radius to 0 and font-size/padding to their initial values.
    tokens_link = re.compile(r'<link[^>]+href="[^"]*tokens\.css"')
    shell_links = re.compile(r'<link[^>]+href="[^"]*(desktop|ethos-ui)\.css"')
    for html_rel in sorted(str(p.relative_to(ROOT)) for p in (ROOT / "frontend").glob("*.html")):
        html = _read(html_rel)
        shell_positions = [m.start() for m in shell_links.finditer(html)]
        if not shell_positions:
            continue
        tokens_positions = [m.start() for m in tokens_link.finditer(html)]
        check(
            f"{html_rel} loads tokens.css before desktop.css/ethos-ui.css (#492)",
            bool(tokens_positions) and max(tokens_positions) < min(shell_positions),
            f"tokens@{tokens_positions} shell@{shell_positions}",
        )
    # Regression guard (#492, AC1): every var(--ui-radius-*), var(--font-*) and
    # var(--space-*) consumed by frontend/static/css/*.css must have a
    # definition in tokens.css — an undefined token silently resolves to the
    # property's initial value (radius 0, default font-size, no padding).
    tokens_css_all = _read("frontend/static/css/tokens.css")
    defined_tokens = set(re.findall(r"(--[\w-]+)\s*:", tokens_css_all))
    consumed: set[str] = set()
    for css_file in sorted((STATIC / "css").glob("*.css")):
        consumed |= set(
            re.findall(
                r"var\((--(?:ui-radius|font|space)-[\w-]+)\)",
                css_file.read_text(encoding="utf-8"),
            )
        )
    missing = sorted(consumed - defined_tokens)
    check(
        "all var(--ui-radius-*/--font-*/--space-*) have tokens.css definitions (#492)",
        not missing,
        str(missing),
    )
    for selector in (
        ".ui-shell",
        ".ui-rail",
        ".ui-main",
        ".ui-panel",
        ".ui-nav-item",
        ".ui-pill",
        ".ui-table",
        ".ui-summary",
        ".ui-tag",
        ".ui-bar",
        ".ui-fields",
        ".ui-empty",
    ):
        check(f"stylesheets define {selector}", selector in css)
    for metric in ("width: 218px", "max-width: 780px"):
        check(f"stylesheet keeps the package metric '{metric}'", metric in css)
    # Radius metric moved to the token scale (#471): tokens.css defines it,
    # ethos-ui.css consumes it via var().
    tokens_css = _read("frontend/static/css/tokens.css")
    check(
        "package radius metric kept as --ui-radius-4xl: 15px",
        "--ui-radius-4xl: 15px" in tokens_css and "var(--ui-radius-4xl)" in css,
    )
    # Regression guard (#471): ethos-ui.css must not grow ad-hoc border-radius
    # values again — the only documented exception is the one-off cmdk-icon tile.
    hardcoded_radii = re.findall(r"border-radius:\s*(\d+px)", css)
    check(
        "ethos-ui.css has no ad-hoc border-radius (token scale, #471)",
        set(hardcoded_radii) <= {"7px"},
        str(hardcoded_radii),
    )
    # Main padding metric moved to the spacing token scale (#486): tokens.css
    # defines the tiers, ethos-ui.css consumes them via var().
    check(
        "package main padding kept as --space-24/28/32 token scale",
        "--space-24: 24px" in tokens_css
        and "--space-28: 28px" in tokens_css
        and "--space-32: 32px" in tokens_css
        and "padding: var(--space-24) var(--space-28) var(--space-32)" in css,
    )
    # Regression guard (#486): ethos-ui.css must not grow ad-hoc font-size px
    # values again — the only documented exception is the one-off 12.5px
    # pkg-source-info strong (between the --font-sm and --font-base tiers).
    ad_hoc_font_sizes = re.findall(r"font-size:\s*([\d.]+px)", css)
    check(
        "ethos-ui.css has no ad-hoc font-size (token scale, #486)",
        set(ad_hoc_font_sizes) <= {"12.5px"},
        str(sorted(set(ad_hoc_font_sizes))),
    )
    # Regression guard (#486): padding/margin/gap in ethos-ui.css may only use
    # --space-* tokens (or non-px units like vh/0/auto) — no ad-hoc px values.
    ad_hoc_spacing = [
        match.group(0).strip()
        for match in re.finditer(
            r"(?<![\w-])(?:padding|margin|gap)(?:-top|-right|-bottom|-left)?\s*:\s*[^;}]*\d+(?:\.\d+)?px[^;}]*",
            css,
        )
    ]
    check(
        "ethos-ui.css has no ad-hoc spacing px (token scale, #486)",
        not ad_hoc_spacing,
        str(ad_hoc_spacing),
    )

    # Regression guard (#478): every pill tone an app uses must be defined in
    # the shared stylesheet — `.ui-pill.error` once shipped undefined and
    # rendered "failed" states as neutral base pills.
    defined_pills = set(re.findall(r"\.ui-pill\.([a-z][a-z-]*)\s*\{", css))
    used_pills: set[str] = set()
    for js in sorted(APPS.glob("*.js")) + sorted((STATIC / "core").glob("*.js")):
        text = js.read_text(encoding="utf-8")
        used_pills.update(re.findall(r"ui-pill ([a-z][a-z-]*)", text))
        used_pills.update(re.findall(r"setPill\('([a-z][a-z-]*)'", text))
    undefined_pills = sorted(used_pills - defined_pills)
    check(
        "every pill tone used by apps is defined (#478)",
        not undefined_pills,
        ", ".join(undefined_pills),
    )

    check("ui-shell exports mountShell", re.search(r"export function mountShell\b", shell) is not None)
    check(
        "shell exposes section/status/pill handles",
        all(token in shell for token in ("setActive", "setStatus", "setPill", "onSection")),
    )
    check("shell keeps aria-current on the active section", "aria-current" in shell)
    check("shell adds data-testid hooks", "data-testid" in shell)
    check("shell does not create window globals", "window." not in shell)

    # ── 2. The rule is documented everywhere ──────────────────────────────
    for rel, label in ((INSTRUCTIONS, "instruction"), (DOC, "spec"), (SKILL, "skill")):
        check(f"app-ui {label} exists", (ROOT / rel).is_file(), rel)
    check("AGENTS.md has the App windows hard rule", "**App windows.**" in _read(AGENTS))
    check(
        "AGENTS.md skill table links app-ui",
        "| App window layout / styling / design system | `app-ui` |" in _read(AGENTS),
    )
    check(
        "frontend rules point at the shell",
        "Window layout (mandatory)" in _read(".github/instructions/frontend.instructions.md"),
    )

    # ── 3. Allowlist is live ───────────────────────────────────────────────
    app_files = {path.name for path in APPS.glob("*.js")}
    stale = sorted(name for name in PENDING if name not in app_files)
    check("PENDING only lists existing apps", not stale, ", ".join(stale))
    unknown = sorted(name for name in SHELL_APPS if name not in app_files)
    check("SHELL_APPS only lists existing apps", not unknown, ", ".join(unknown))

    # ── 4. Migrated apps follow the contract ──────────────────────────────
    style_offenders = [
        name for name in sorted(app_files) if INLINE_STYLE.search((APPS / name).read_text(encoding="utf-8"))
    ]
    check("no app injects <style> at runtime", not style_offenders, ", ".join(style_offenders))

    migrated = sorted(name for name in SIMPLE_APPS if name not in PENDING)
    for name in migrated:
        text = (APPS / name).read_text(encoding="utf-8")
        # Strip comments before the colour scan — a comment may legitimately
        # cite an issue number like "#100:" or a hex value (#93 lesson).
        code_only = "\n".join(line for line in text.splitlines() if not line.strip().startswith(("//", "*", "/*")))
        check(
            f"{name} imports mountShell",
            "from '../core/ui-shell.js'" in text or "from '/static/core/ui-shell.js'" in text,
        )
        check(f"{name} has no injected <style>", not INLINE_STYLE.search(text))
        check(f"{name} has no glass-card", "glass-card" not in text)
        check(f"{name} has no app-tab strip", "app-tab" not in text)
        check(
            f"{name} has no hardcoded hex colour",
            not HEX_COLOUR.search(code_only),
            ", ".join(HEX_COLOUR.findall(code_only)[:3]),
        )
        check(f"{name} has no raw white/black text colour", not RAW_COLOUR.search(code_only))

    # Exceptions never grow: every non-exception app must either use the shell
    # or be on the allowlist.
    for name in sorted(app_files):
        if name in LAYOUT_EXCEPTIONS or name in PENDING:
            continue
        check(f"{name} is covered by the shell contract", name in SHELL_APPS, name)

    # ── 5. Settings is the reference implementation ────────────────────────
    settings = (APPS / "settings.js").read_text(encoding="utf-8")
    check("Settings uses mountShell", "mountShell(" in settings)
    for section in SETTINGS_SECTIONS:
        check(f"Settings has the {section} section", f"id: '{section}'" in settings)
    for testid in SETTINGS_TESTIDS:
        check(f"Settings keeps data-testid {testid}", testid in settings)
    check("Settings has no window._ethos* globals", "window._ethos" not in settings)
    check("Settings has no inline onclick handlers", "onclick=" not in settings)
    check("Settings has no inline style attributes", 'style="' not in settings)
    check(
        "Settings has no hardcoded hex colour",
        not HEX_COLOUR.search(settings),
        ", ".join(HEX_COLOUR.findall(settings)[:3]),
    )
    check("Settings has no raw white/black text colour", not RAW_COLOUR.search(settings))

    # Share links rows are style-free: the URL cell and row actions use the
    # .ui-* classes in ethos-ui.css (audit #66 F-style / #280).
    share_links = (APPS / "share-links.js").read_text(encoding="utf-8")
    check("share-links.js has no inline style attributes", 'style="' not in share_links)
    check("share-links.js uses the sl-url-cell class", "sl-url-cell" in share_links)

    # ── 6. Every registered app has an icon ───────────────────────────────
    # The desktop grid and the app drawer both fall back to a core/icons.js
    # glyph when a branded tile is missing, so a new app silently ships with
    # the wrong icon system. `shared-links` did exactly that (no glyph, no
    # gradient).
    registry_src = _read(REGISTRY_JS)
    icons_src = _read(APP_ICONS_JS)
    registry_ids = [
        a or b for a, b in re.findall(r"^\s{4}(?:'([a-z-]+)'|([a-z]+)):\s*\{\s*id:", registry_src, re.MULTILINE)
    ]
    check("registry ids are discoverable", len(registry_ids) >= 15, str(registry_ids))
    glyph_block = icons_src.split("export const APP_ICON_GRADIENTS", 1)[0]
    gradient_block = icons_src.split("export const APP_ICON_GRADIENTS", 1)[1]
    glyph_keys = [a or b for a, b in re.findall(r"^\s{4}(?:'([a-z-]+)'|([a-z]+)):\s*'", glyph_block, re.MULTILINE)]
    gradient_keys = [
        a or b for a, b in re.findall(r"^\s{4}(?:'([a-z-]+)'|([a-z]+)):\s+'", gradient_block, re.MULTILINE)
    ]
    for app_id in registry_ids:
        check(f"app icon glyph exists for {app_id}", app_id in glyph_keys, app_id)
        check(f"app icon gradient exists for {app_id}", app_id in gradient_keys, app_id)
    duplicates = sorted({key for key in glyph_keys if glyph_keys.count(key) > 1})
    check("app icon glyphs have no duplicate keys", not duplicates, ", ".join(duplicates))

    # ── 7. Cross-app integration (2.29.0) ─────────────────────────────────
    def app_src(name: str) -> str:
        return (APPS / name).read_text(encoding="utf-8")

    check("System Services merged into Service Manager", not (APPS / "systemd.js").exists())
    check("Service Manager has the EthOS NAS tab", "['ethos', 'EthOS NAS']" in app_src("services.js"))
    check("Service Manager opens Logs per row", "openLogs(" in app_src("services.js"))
    check("Services: EthOS card offers logs", 'data-ethos-action="open-logs"' in app_src("services.js"))

    check("SMART opens the attribute detail", "/api/smart/${encodeURIComponent(name)}" in app_src("smart.js"))
    check("SMART charts the persisted history", "/api/smart/history" in app_src("smart.js"))
    check("SMART can run self-tests", "/self-test" in app_src("smart.js"))
    check("SMART shows the RAID panel", "/api/smart/raid" in app_src("smart.js"))
    # Role gate (#273): self-test actions are admin-only on the backend
    # (require_admin) — non-admins must not see the Short/Long/Abort buttons.
    _detail_src = app_src("smart.js").split("function _detailHtml", 1)[1]
    check(
        "SMART hides self-test buttons from non-admins (#273)",
        "isAdmin" in app_src("smart.js")
        and "const canTest = isAdmin();" in _detail_src
        and 'data-selftest="short"' in _detail_src.split("canTest ?", 1)[1],
    )
    # Silent-fail guard (#274): a /api/smart/raid fetch error must render an
    # error card with Retry, never an empty innerHTML.
    _raid_catch = app_src("smart.js").split("async function loadRaid", 1)[1].split("function _raidCard", 1)[0]
    check(
        "SMART RAID fetch errors show a retryable error card (#274)",
        "errorState(" in _raid_catch
        and "wireStateActions(host, { retry: () => loadRaid() })" in _raid_catch
        and "host.innerHTML = '';" not in _raid_catch,
    )
    check("Cron previews schedules", "/api/cron/preview" in app_src("cron.js"))
    check("Processes can force-kill", "signal=${encodeURIComponent(signal)}" in app_src("processes.js"))
    check("Processes link to container logs", "openLogs({ container:" in app_src("processes.js"))
    check("Network shows live interface rates", "data-rx-rate" in app_src("network.js"))
    check("Network links to the firewall", "data-open-firewall" in app_src("network.js"))
    check("Search keeps recent queries", "ethos-us-recent" in app_src("search.js"))
    check("Overview drills down by app", "data-open-app" in app_src("overview.js"))
    check("Overview surfaces health alerts", "/api/health/status" in app_src("overview.js"))
    check("Settings accepts a section deep link", "consumeContext('settings')" in app_src("settings.js"))

    # XSS guard (#1148): endpoint_backup must use apiRequest and DOM APIs, not innerHTML with API data
    _eb_src = app_src("endpoint_backup.js")
    check(
        "endpoint_backup imports apiRequest (#1148)",
        "import { apiRequest } from '../core/api.js'" in _eb_src,
    )
    check(
        "endpoint_backup uses apiRequest, not raw fetch (#1148)",
        "apiRequest(`" in _eb_src and "fetch(API" not in _eb_src and "credentials:'include'" not in _eb_src,
    )
    check(
        "endpoint_backup has no innerHTML interpolation with API data (#1148)",
        "innerHTML = `<strong>" not in _eb_src and "innerHTML = gens.generations.map" not in _eb_src,
    )
    check("app-links module exists", (STATIC / "core" / "app-links.js").is_file())
    links_src = _read("frontend/static/core/app-links.js")
    check(
        "app-links exports the context API",
        all(token in links_src for token in ("setContext", "consumeContext", "openPathInFiles")),
    )
    check("command palette module exists", (STATIC / "core" / "command-palette.js").is_file())
    palette_src = _read("frontend/static/core/command-palette.js")
    for section in SETTINGS_SECTIONS:
        check(f"palette knows the {section} settings section", f"['{section}'" in palette_src)
    check("palette is wired in app.js", "initCommandPalette" in _read("frontend/static/app.js"))
    # #239: app.js is the bootstrap — imports + wiring only; renderers belong
    # in dedicated modules (package-windows.js, apps/*.js) and widgets in core/*.js.
    _app_js_lines = len(_read("frontend/static/app.js").splitlines())
    check("app.js stays slim: imports + wiring (#239)", _app_js_lines < 150, f"{_app_js_lines} lines")
    check(
        "no app parks a share context on window",
        not [name for name in sorted(app_files) if "window.__fmShareCtx" in app_src(name)],
    )

    # ── 8. Login overlay uses theme tokens (#93) ───────────────────────────
    # The static overlay in index.html must not hardcode colours: the light
    # theme (the default) needs readable title/inputs/error text.
    overlay_block = index_html.split('<div id="loginOverlay"', 1)[1].split("</div>\n    </div>", 1)[0]
    # Strip comments first — a comment may legitimately mention #ef4444 etc.
    overlay_code = "\n".join(
        line for line in overlay_block.splitlines() if not line.strip().startswith(("//", "*", "/*"))
    )
    check(
        "login overlay has no hardcoded white text",
        not re.search(r"color\s*:\s*(?:#|white\b)", overlay_code, re.IGNORECASE),
    )
    check("login overlay has no hardcoded dark input fill", "rgba(0,0,0,0.25" not in overlay_block)
    check("login overlay has no hardcoded error red", "#ef4444" not in overlay_block)
    tokens_css = _read("frontend/static/css/tokens.css")
    for token in ("--login-title", "--login-input-bg", "--login-input-text", "--login-error-text"):
        check(
            f"tokens.css defines {token} twice (dark base + light override)",
            tokens_css.count(token) >= 2,
            str(tokens_css.count(token)),
        )

    # ── 9. index.html budget + no runtime style injection (#232, parent #34) ──
    # Parent AC1: index.html stays under 300 lines — no <style> blocks and no
    # inline app scripts (the single Tailwind vendor-config line is the only
    # exception). Parent AC2: no app/core JS creates a style element at
    # runtime; books/epub.js styling the EPUB document inside its iframe is
    # the documented exception.
    # Budget raised 300 → 310 (ticket 622): the Notification Center settings
    # box gained the admin-only off-device delivery container (#notifDelivery).
    index_lines = index_html.splitlines()
    check("index.html stays under 310 lines", len(index_lines) < 310, str(len(index_lines)))
    check("index.html has no <style> block", "<style" not in index_html)
    inline_scripts = [m.strip() for m in re.findall(r"<script>(.*?)</script>", index_html, re.DOTALL)]
    tailwind_config = "tailwind.config = { darkMode: 'class' };"
    stray_scripts = [s for s in inline_scripts if s and s != tailwind_config]
    check(
        "index.html has no inline app scripts (Tailwind config excepted)",
        not stray_scripts,
        f"{len(stray_scripts)} inline script block(s)",
    )
    check("index.html links login.css", "/static/css/login.css" in index_html)
    check(
        "index.html loads the extracted pre-auth scripts",
        "/static/js/login.js" in index_html and "/static/js/theme.js" in index_html,
    )
    for rel in ("frontend/static/js/login.js", "frontend/static/js/theme.js"):
        check(f"{rel} exists", (ROOT / rel).is_file(), rel)

    style_create = re.compile(r"createElement\(\s*['\"]style['\"]\s*\)")
    runtime_style_exempt = {"books/epub.js"}  # styles the EPUB document inside its iframe
    style_offenders = []
    for js_path in sorted(STATIC.rglob("*.js")):
        if "vendor" in js_path.parts:
            continue
        rel = js_path.relative_to(STATIC).as_posix()
        if rel in runtime_style_exempt:
            continue
        if style_create.search(js_path.read_text(encoding="utf-8")):
            style_offenders.append(rel)
    check("no app/core JS creates a style element at runtime", not style_offenders, ", ".join(style_offenders))

    # The terminal stylesheet rides on tokens.css (--status-*, --on-accent);
    # strip comments first — an issue number like #232 is not a colour (#93).
    # Trailing `/* … */` tails go too: #270 cites its ticket inline
    # (`padding: 0; /* #270 — WCAG 2.5.5 */`) and #270 would read as a hex.
    CSS_COMMENT = re.compile(r"/\*.*?\*/")
    terminal_css = _read("frontend/static/css/terminal.css")
    terminal_code = "\n".join(
        CSS_COMMENT.sub("", line)
        for line in terminal_css.splitlines()
        if not line.strip().startswith(("//", "*", "/*"))
    )
    check(
        "terminal.css has no hardcoded hex colour",
        not HEX_COLOUR.search(terminal_code),
        ", ".join(HEX_COLOUR.findall(terminal_code)[:3]),
    )

    # ── 9b. Files/Terminal app code carries no loose colours (#81) ─────────
    # The app-ui rule bans hardcoded colours in app code. Files and Terminal are
    # documented layout exceptions, but their colours live in tokens: semantic
    # states use --ui-*/--status-* (ethos-ui.css/tokens.css) and the decorative
    # sidebar category palette uses the documented --fm-cat-* block (files.css).
    # Zero-tolerance scan so the compliant state cannot regress. Strip whole-line
    # comments AND trailing `// …` tails first — an issue number like (#228) is
    # not a colour (#93 lesson); the quote guard keeps string literals intact.
    RGBA_COLOUR = re.compile(r"rgba?\(\s*\d")
    EOL_COMMENT = re.compile(r"//[^'\"]*$")
    fm_js_files = ["frontend/static/apps/files.js", "frontend/static/apps/terminal.js"] + [
        f"frontend/static/apps/files/{p.name}" for p in sorted((APPS / "files").glob("*.js"))
    ]
    for rel in fm_js_files:
        raw = _read(rel)
        code_lines = []
        for line in raw.splitlines():
            if line.strip().startswith(("//", "*", "/*")):
                continue
            code_lines.append(EOL_COMMENT.sub("", line))
        code_only = "\n".join(code_lines)
        hex_hits = HEX_COLOUR.findall(code_only)
        rgba_hits = RGBA_COLOUR.findall(code_only)
        check(f"{rel} has no hardcoded hex colour (#81)", not hex_hits, ", ".join(hex_hits[:3]))
        check(f"{rel} has no raw rgb/rgba colour (#81)", not rgba_hits, ", ".join(rgba_hits[:3]))

    # ── 10. Icon unification (#229) — one icon module for shell chrome ─────
    # Decorative emoji/symbols never render in the shell core: every glyph is
    # a stroke SVG in core/icons.js PATHS, drawn through uiIcon() so it
    # inherits currentColor in both themes. Branded tile artwork (app-icons.js)
    # and package manifest icons are documented exceptions and live elsewhere.
    # The arrow block stays allowed (→ is prose in comments/labels); ↩ and the
    # other decorative symbols below are not.
    shell_icon_files = (
        "frontend/static/core/registry.js",
        "frontend/static/core/window-manager.js",
        "frontend/static/core/command-palette.js",
        "frontend/static/apps/app-drawer.js",
        # Heavy tail of the icon unification (#233): Files and Terminal.
        "frontend/static/apps/files.js",
        "frontend/static/apps/terminal.js",
    )
    decorative = re.compile(
        "[\U0001f000-\U0001faff\u2600-\u27bf\u2b00-\u2bff\ufe0f\u25a0-\u25ff\u22a1\u2300-\u23ff\u21a9]"
    )
    for rel in shell_icon_files:
        src = _read(rel)
        found = decorative.findall(src)
        check(f"{rel} has no decorative emoji", not found, "".join(found[:5]))
        importer = "../core/icons.js" if rel.startswith("frontend/static/apps/") else "./icons.js"
        check(f"{rel} imports uiIcon from core/icons.js", f"from '{importer}'" in src)
    icons_js_src = _read("frontend/static/core/icons.js")
    for glyph in (
        "wrench",
        "list",
        "fileText",
        "receipt",
        "package",
        "clock",
        "link",
        "share",
        "monitor",
        "pin",
        "window",
        "undo",
        "grid",
        "image",
        "maximize",
        "restore",
    ):
        check(f"icons.js PATHS defines '{glyph}'", re.search(rf"^\s+{glyph}: '<", icons_js_src, re.M) is not None)

    # ── 10b. Icon size scale (#487) — chrome icons use ICON_SIZES, not ad-hoc px ──
    # core/icons.js exports the chrome scale (sm/md/lg/xl = 12/13/14/16) and
    # the documented feature tier (≥18 px: state glyphs, app tiles, brand mark).
    # Chrome call sites in core/ must reference ICON_SIZES.* / FEATURE_ICON_SIZES.*
    # — numeric literals are only allowed for the feature tier. This is the
    # guard the apps/ migration (#488) builds on.
    icons_src = _read("frontend/static/core/icons.js")
    check(
        "icons.js exports the chrome icon scale (#487)",
        re.search(
            r"export const ICON_SIZES = Object\.freeze\(\{[^}]*sm: 12[^}]*md: 13[^}]*lg: 14[^}]*xl: 16",
            icons_src,
        )
        is not None,
    )
    check(
        "icons.js documents the feature tier + DEFAULT_SIZE (#487)",
        "FEATURE_ICON_SIZES" in icons_src and "DEFAULT_SIZE" in icons_src,
    )
    sized_call = re.compile(r"(?:uiIcon|glyph)\(\s*[^,)]+,\s*(\d+)\s*\)")
    feature_sizes = {18, 24, 26, 28, 30}  # DEFAULT_SIZE + FEATURE_ICON_SIZES values
    for js in sorted((STATIC / "core").glob("*.js")):
        rel = str(js.relative_to(ROOT))
        if rel == "frontend/static/core/icons.js":
            continue
        src = _read(rel)
        bad = [int(m) for m in sized_call.findall(src) if int(m) not in feature_sizes]
        check(f"{rel} has no ad-hoc chrome icon px (#487)", not bad, str(bad[:5]))
        if "ICON_SIZES." in src or "FEATURE_ICON_SIZES." in src:
            check(
                f"{rel} imports the icon scale (#487)",
                re.search(r"import \{[^}]*ICON_SIZES[^}]*\} from '\./icons\.js'", src) is not None,
            )

    # ── 10c. Icon size scale in apps/ (#488) — chrome px on ICON_SIZES, feature tier literal ──
    # The apps/ migration of #487: every uiIcon call-site under apps/ passes the
    # chrome scale (ICON_SIZES.sm/md/lg/xl = 12/13/14/16) as a token, never an
    # ad-hoc pixel literal. Numeric literals are only allowed for the documented
    # feature tier (≥18 px: empty-state/hero glyphs like 22/32/40/44, app-tile
    # fallbacks) — see FEATURE_ICON_SIZES in core/icons.js. Variable sizes (e.g.
    # packages.js _icon tile fallback) are content exceptions and carry no literal.
    for js in sorted(APPS.rglob("*.js")):
        rel = str(js.relative_to(ROOT))
        src = _read(rel)
        bad = [int(m) for m in sized_call.findall(src) if int(m) < 18]
        check(f"{rel} has no ad-hoc chrome icon px (#488)", not bad, str(bad[:5]))
        if "ICON_SIZES." in src:
            check(
                f"{rel} imports the icon scale (#488)",
                re.search(r"import \{[^}]*ICON_SIZES[^}]*\} from '(?:\.\./)+core/icons\.js'", src) is not None,
            )

    # ── 11. Emoji-regression guard (#234) — apps + core chrome stay emoji-free ───
    # The long tail of the icon unification: every file under apps/ and core/
    # is scanned with the same decorative-emoji regex as section 10, so a new
    # emoji anywhere in the app/core chrome fails the guard. The only exempt
    # file is the branded tile artwork (documented content exception).
    icon_exempt = {
        "frontend/static/core/app-icons.js",  # branded tile art — content, not chrome
    }
    for js in sorted(list(APPS.glob("*.js")) + list((STATIC / "core").glob("*.js"))):
        rel = str(js.relative_to(ROOT))
        if rel in icon_exempt:
            continue
        found = decorative.findall(_read(rel))
        check(f"{rel} carries no decorative emoji (#234)", not found, "".join(found[:5]))

    # ── 12. Modal-button tokens + disabled cursor (#479) ───────────────────
    # The desktop modal's .ethos-modal-btn-* system and the app-shell .ui-btn
    # system must stay on theme tokens: no hardcoded #dc2626/#ffffff in the
    # modal-button rules (danger fill lives in --danger-fill/--on-danger, see
    # tokens.css), and both systems agree on the disabled cursor.
    desktop_css = _read("frontend/static/css/desktop.css")
    modal_btn_rules = [
        line for line in desktop_css.splitlines() if ".ethos-modal-btn" in line and ("{" in line or "}" not in line)
    ]
    modal_hex = HEX_COLOUR.findall("\n".join(modal_btn_rules))
    check(
        "desktop.css .ethos-modal-btn-* rules carry no hardcoded hex (#479)",
        not modal_hex,
        ", ".join(modal_hex[:3]),
    )

    def _disabled_cursor(css_text: str, selector: str) -> str:
        m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css_text)
        if not m:
            return ""
        c = re.search(r"cursor:\s*([\w-]+)", m.group(1))
        return c.group(1) if c else ""

    ui_cursor = _disabled_cursor(_read(CSS), ".ui-btn:disabled")
    modal_cursor = _disabled_cursor(desktop_css, ".ethos-modal-btn:disabled")
    check(
        "disabled cursor is consistent across both button systems (#479)",
        ui_cursor == modal_cursor and ui_cursor == "not-allowed",
        f".ui-btn={ui_cursor!r} .ethos-modal-btn={modal_cursor!r}",
    )

    # The Terminal toolbar buttons (A−/A+/Clear) use .ui-tool-btn instead of
    # inline font-size/padding styles.
    term_src = _read("frontend/static/apps/terminal.js")
    tool_btn_lines = [
        line
        for line in term_src.splitlines()
        if ("_termFont(-1)" in line or "_termFont(1)" in line or "term-clear-btn" in line)
    ]
    check(
        "terminal.js toolbar buttons carry no inline style (#479)",
        len(tool_btn_lines) == 3 and all("style:" not in line and "ui-tool-btn" in line for line in tool_btn_lines),
        f"{len(tool_btn_lines)} button line(s)",
    )

    print()
    if failures:
        print(f"{len(failures)} app-UI check(s) failed")
        return 1
    print("All app-UI checks passed")
    return 0


SIMPLE_APPS = tuple(
    name for name in sorted(SHELL_APPS) if name not in {"files.js", "terminal.js", "app-drawer.js", "fm-controls.js"}
)


if __name__ == "__main__":
    sys.exit(main())
