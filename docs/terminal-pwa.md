# Terminal PWA (`/terminal`) — Spec & AI Handoff

Installable standalone page for the EthOS browser terminal (issue #4): run a shell, an `su`
session, a container or an AI agent CLI from a phone or a pinned desktop/browser window, and get
a **notification when something finishes** — a long command completing, or the session ending
(e.g. `pi` finished its task and exited). No sound (owner decision, 2026-12): notification only.

The desktop window (`frontend/static/apps/terminal.js`, spec `docs/terminal.md`) is unchanged;
this page reuses the same backend (`WS /ws/terminal/{target}`, `GET /api/terminal/options`) and
the same vendored xterm.js. Everything below verified against the code on 2026-12-10.

## Why a separate page

The desktop shell is a window manager — unusable on a phone, and it cannot be *pinned* as an app.
`/terminal` is a standalone document with its own manifest (same pattern as `/notes`, `/videos`,
`/music`, `/books`), so Android/desktop browsers install it as an app with its own task.

Mobile key bar: on touch devices (`pointer: coarse`) the PWA docks an on-screen key bar above the
keyboard — modelled on Termius' "keyboard add-on" and Termux' classic `extra-keys` rows:

- **Modifiers/basics:** `Fn`, `Ctrl`, `Alt` (sticky toggles), `Esc`, `Tab`
- **Arrows:** `← ↑ ↓ →` — hold to auto-repeat (delay/interval depend on the repeat-speed setting,
  stops on release/slide-off/blur), like Termius' "holding longer produces a continuous series of
  keystrokes"
- **Navigation:** `Home`, `End`, `PgUp`, `PgDn`
- **Special characters (#596):** `/ | ~ - _ .` — paths and flags (`/etc`, `--help`,
  `~/.bashrc`) without opening the soft keyboard, Termux `extra-keys` style. Plain bytes
  travel the same `data-seq` path; an armed Ctrl/Alt remaps them exactly like a
  soft-keyboard character (Ctrl+`_` → `\x1f`, Alt+`/` → `\x1b/`; Ctrl+`/` has no control
  mapping and sends `/`). The row hides while the Fn page is up, like arrows/nav.
- **Function keys (#598):** `Fn` swaps the arrow/nav groups for three hidden pages `F1–F4`,
  `F5–F8`, `F9–F12` (standard xterm sequences, see below). Tapping any F-key sends its sequence
  and returns to the normal page; re-tapping `Fn` or switching tabs also disarms it. An armed
  Ctrl/Alt never modifies F-keys — they are raw sequences, as vi/emacs users expect.

Sticky modifiers latch (`aria-pressed` + accent highlight) and are consumed by the next key:
Ctrl+letter sends the control character a hardware keyboard would produce (Ctrl+C → `\x03`,
Ctrl+L → `\x0c`, …), Alt+letter gets an ESC/meta prefix, and Ctrl+←/→ on the bar sends
`\x1b[1;5D/C` (word motion). Re-tapping a modifier, switching tabs or releasing a held arrow
disarms it. The remap happens in `term.onData`, so soft-keyboard and hardware keyboards behave
identically. The bar respects `env(safe-area-inset-bottom)`, uses compact 18 px tap targets
(#742 — owner resize, −60 % from the #270 44 px targets) with
`touch-action: none` (long-press never selects/pops a menu), is hidden on desktop, and taps send
VT escape sequences to the active PTY via WebSocket without blurring xterm's helper textarea.

### F-key sequences (#598)

The F pages send exactly what xterm.js sends for hardware function keys:

| Key | Sequence | Key | Sequence |
|---|---|---|---|
| F1 | `\x1bOP` | F7 | `\x1b[18~` |
| F2 | `\x1bOQ` | F8 | `\x1b[19~` |
| F3 | `\x1bOR` | F9 | `\x1b[20~` |
| F4 | `\x1bOS` | F10 | `\x1b[21~` |
| F5 | `\x1b[15~` | F11 | `\x1b[23~` |
| F6 | `\x1b[17~` | F12 | `\x1b[24~` |

### Key bar settings (#598)

Two more menu rows follow the command-alerts pattern (localStorage, applied live at tap/press
time — no rebinding, no reload):

| Setting | Storage key | Values |
|---|---|---|
| Key repeat speed | `ethos-terminal-pwa-repeat` | `slow` 700/150 ms · `normal` 450/90 ms (default) · `fast` 280/50 ms |
| Haptic feedback | `ethos-terminal-pwa-haptics` | `off` (default) · `on` |

Haptics fire a single 10 ms `navigator.vibrate` tick on explicit Ctrl/Alt arm/disarm taps only —
never on typed characters or F-keys — and only when the platform exposes the Vibration API
(iOS/Safari: silent no-op). Default is off so unexpected buzzing never surprises anyone.

### Key bar customization (#597)

Power users can reorder/hide the key bar groups: **⋯ menu → Customize key bar** opens a layout
editor above the live bar (the menu entry shows on touch devices only, where the bar itself is
visible). The editor lists the four customizable groups in their current order — **Modifiers &
basics**, **Arrows**, **Navigation**, **Special characters** — each with ↑/↓ move and Hide/Show
toggle buttons (real `<button>`s: keyboard- and screen-reader-accessible, compact 18 px targets
per #742). The
F-key pages are fixed and not part of the model.

- Every change persists immediately to `localStorage` key `ethos-terminal-pwa-keybar-layout` as
  `{ "v": 1, "order": [...], "hidden": [...] }` — client-side only, no backend surface. The bar is
  one global element shared by all tabs, so the layout survives reloads and tab switches alike.
- The stored value is schema-validated on load: wrong version, unknown/missing/duplicated ids or
  wrong types fall back to the default layout — a corrupt value can never brick the bar or throw
  at boot (`parseKeybarLayout`).
- **Reset to defaults** restores `mod, arrows, nav, chars` all visible; users without a stored key
  always get the default (historic) layout.
- Entering the editor disarms the Fn page (it edits the normal layout); **Done** returns focus to
  the terminal. Hiding *Modifiers & basics* also hides Fn/Ctrl/Alt/Esc/Tab — recoverable via Reset
  (the menu entry stays reachable from the topbar, so there is no lockout).

### Gesture layer (#595)

Two pointer gestures on top of the tap/hold semantics — no new keys, no settings:

- **Long-press + drag steering** — hold any arrow and slide the finger onto an adjacent one: the
  auto-repeat stream switches to the new direction at once (one frame, then repeating with no
  restart delay), so a held Ctrl keeps working for word motions while steering. Sliding off every
  arrow stops the stream — the same stop paths as #594 (release, slide-off, blur). One hold at a
  time; a second finger on an arrow is ignored.
- **Double-tap = Tab** — two taps on the bar background (the gaps and padding, never a key) within
  350 ms insert one Tab. Keys keep their single-tap semantics and the phantom-click guard is
  untouched.
- **Scrub anchor ←/→ (#738)** — hold the key bar background and slide horizontally. When the slide
  exceeds ~12 px to the left/right, the corresponding arrow (←/→) starts auto-repeating with the
  same stop paths as #595: release, slide-off, blur. This adapts the original Termius “space + slide”
  idea to the EthOS bar (no space key). UI decision: use background hold + slide rather than adding a
  new key. The anchor is the wide bar background, so the gesture is discoverable without new UI.
  See issue #773 for the adaptation request.

*Adaptation note:* the original Termius idea also had “space + slide” (scrubbing arrows from the
space bar). The EthOS key bar has no space key — adding one is new-key territory (out of #595’s
scope), so the gesture ships without it; a scrub anchor is a candidate follow-up.

| Property | Value |
|---|---|
| id / start_url / scope | `/terminal` |
| display | `standalone` |
| orientation | any (portrait first) |
| theme colour | `#0f172a` |
| icons | `terminal-192`, `terminal-512`, `terminal-maskable-512`, apple-touch 180 |

**Admin-only by construction.** Every terminal target bypasses `path_scope` and file permissions,
so the backend answers 403/close-4003 for non-admins (`docs/terminal.md`). The page shows an
"admin access required" card when `/api/terminal/options` answers 403 — there is deliberately no
non-admin mode.

## File map

| What | Where |
|---|---|
| Page shell | `frontend/terminal.html` |
| Manifest | `frontend/manifest-terminal.webmanifest` |
| Styles | `frontend/static/css/terminal.css` (mobile-first, shared `tokens.css`) |
| App logic | `frontend/static/terminal/terminal.js` |
| Completion detection | `frontend/static/terminal/completion.js` (pure, no DOM — unit-testable) |
| Zsh-style suggestions | `frontend/static/terminal/suggest.js` (pure input-line model, no DOM) |
| Completion/history API | `POST /api/terminal/complete`, `POST /api/terminal/history` (`backend/routers/terminal.py`) |
| Backend marker injection | `backend/routers/terminal.py` (`_build_env` → `PROMPT_COMMAND`) |
| Public paths + serve routes | `backend/main.py` (`/terminal`, `/terminal/`, `/manifest-terminal.webmanifest`) |
| Worker precache | `frontend/sw.js` (`SHELL_URLS` + navigate fallback) |
| Desktop-notify helper | `frontend/static/core/notification-center.js` (`desktopNotify`) |
| Icons | `scripts/make_icons.py` (`render_terminal`) → `frontend/static/icons/terminal-*.png` |
| Tests | `tests/test_terminal_pwa.py`, `tests/test_terminal_complete.py`, `tests/test_terminal.py` (env injection), `tests/test_pwa_assets.py` |

## Command-finished detection (the interesting part)

A PTY has no concept of "a command finished". The standard solution is shell integration with
semantic-prompt escape sequences (OSC 133, as used by VS Code / WezTerm / Kitty). EthOS keeps it
minimal and **never touches user dotfiles**:

1. **Backend injection.** `_build_env()` sets `PROMPT_COMMAND` in the session environment for
   bash-based targets (`host`, `sudo`, `user:`, `container:`). Bash imports shell variables from
   its environment, and the NAS profiles do not overwrite `PROMPT_COMMAND` (verified: only a
   commented line in `/etc/bash.bashrc`), so after every command bash evaluates:

   ```bash
   __ethos_done() { local __rc=$?; printf '\033]ethos-done;%s\007' "$__rc"; }; __ethos_done
   ```

   The marker is an OSC string — invisible in any terminal emulator, harmless to the desktop app,
   which does not parse it. `agent:` targets get no injection (no shell; see below).

2. **Frontend detection.** `terminal/completion.js` is a pure module: `feed(text)` scans the PTY
   output stream (across chunk boundaries, bounded scan buffer) for `]ethos-done;<rc>` and calls
   `onDone({ exitCode, elapsedMs })`; `noteEnter()` records Enter keystrokes. Elapsed time is
   measured from the **last Enter** to the marker — prompt-to-marker would count idle-at-prompt
   time and fire false alerts. Alerts are suppressed for `exitCode === 130` (the user hit Ctrl+C —
   an interruption, not a completion) and below the configured threshold.

3. **Threshold.** localStorage `ethos-terminal-pwa-alerts`: `off` / `10000` / `30000` (default) /
   `120000` ms. Menu select in the page header area.

### Known degradation (documented, accepted)

- `sudo` and `user:` targets reset the environment (`sudo` env_reset, `su -`), so `PROMPT_COMMAND`
  does not survive → **no per-command alerts** on those targets. Session-end alerts still work
  (they need no shell cooperation). Fixing this would require sudoers changes — out of scope.
- Containers whose image overwrites `PROMPT_COMMAND` in `/etc/bash.bashrc`/`~/.bashrc` degrade the
  same way. Detection is best-effort by design; nothing breaks when the marker never arrives.
- `sh`-only images (alpine/busybox fallback) have no `PROMPT_COMMAND` → same degradation.

## Session-end alerts ("pi ended a task")

Agent CLIs run directly (no shell), so completion == process exit == WebSocket close 1000. The
page notifies **once per session** when a previously-connected session closes with 1000
("session ended — shell exited"). Transient drops (network) do not notify — `core/ws.js`
reconnects and tmux re-attaches (`docs/terminal.md`).

## Notifications plumbing (global rules, docs/notifications.md)

- In-page feedback: `notify({ kind, title, message })` from `core/notification-center.js`
  (toast; the page hosts `#toastContainer` like `/notes`).
- OS-level alerts: new export **`desktopNotify({ title, message, tag })`** in
  `core/notification-center.js` — the `Notification` API stays inside the core module (rule 4).
  It shows nothing when permission is not granted or the page is visible (the toast covers that
  case); `_maybeDesktopNotification` now delegates to it.
- Permission: explicit "Enable notifications" menu button → `requestNotificationPermission()`
  (same helper the Notes PWA uses). No settings toggle beyond that; no Web Push (the completion
  event is client-side, there is no backend event to push).
- No sound anywhere (issue owner decision).

## Auth, tabs & terminal-native login

- Reuses `localStorage.token` (desktop session shared with this browser); otherwise a sign-in
  card posts `/api/auth/login` (same flow as `/notes`). The EthOS sign-in (admin) is only the
  API gate — the Linux shell login happens **inside the terminal**:
- **No target dropdown — straight into a shell (#750).** Every new tab opens the backend `host`
  target: `bash --login` runs as the service account with **no login/password prompt**, so commands
  (e.g. `ssh user@host`) work immediately. The terminal-native Linux login is no longer the default;
  it stays reachable through the URL escape hatch — `?target=login` prints `login: ` in the PTY and
  `su - <login>` prompts for the password inside xterm (a failed attempt prints `Login failed — try
  again.` and re-prompts; `exit` ends the session), while `?target=user:<name>` /
  `?target=container:<name>` / `?target=agent:<name>` open those targets directly. Nothing is stored
  — no password memory, no extra `Shell login` card. **Trade-off (owner decision, #750):** on the NAS
  itself the default shell runs as `ethos-nas` (service account), not your own user — use
  `?target=login` or `su - <user>` inside the shell to become yourself. The desktop app keeps its
  target picker and login flow unchanged.
- **Tabs.** The tab strip under the header (`+` adds a tab, `×` closes it; closing the last tab
  opens a fresh host-shell tab) keeps one xterm + WebSocket + tmux session per tab. Tabs persist in
  localStorage `ethos-terminal-pwa-tabs` as `{active, tabs: [{sid, target, login}]}`; a reload
  restores every tab and re-attaches its tmux session (`sid`), active tab included.
- **Zsh-style suggestions.** `terminal/suggest.js` tracks the readline buffer from keystrokes
  (printable, DEL, Ctrl+U/C, Enter; arrow/Tab input marks the model dirty until the next Enter)
  and extracts the token under the end of the line. After a 120 ms debounce the page posts
  `{target, sid, line, cursor}` to `POST /api/terminal/complete` and renders the returned
  `suggestions` (`{value, label, kind, replace}`, `kind` = `dir|file|command|history`,
  `replace` = `word|line`) as a chip strip above the terminal. Tapping a chip sends the right
  bytes to the PTY: backspaces + value for a word (`dir` values end in `/`, so accepting invites
  the next completion), or Ctrl+U + value for a full recent command. Paths are listed from the
  tab's tmux cwd (`_pane_current_path`, else the login home), commands from `PATH` + builtins,
  and recent commands from the per-user history store (`<DATA_DIR>/terminal_history.json`,
  recorded via `POST /api/terminal/history` on Enter, capped at 500, consecutive duplicates
  collapsed). Both endpoints are admin-only; completion only lists names and never runs a shell.
- `core/ws.js` `connectWs()` appends the JWT (`?token=`), handles backoff and stop codes
  (`1000, 4002, 4003, 4004`), heartbeat 30 s — same options as the desktop app.

## Clipboard paste

Text pastes go through xterm's own handler (Ctrl/Cmd+V is left to the browser —
see `attachCustomKeyEventHandler`). Image pastes are intercepted **in the capture
phase** (xterm's own `paste` handler calls `ev.stopPropagation()`, so a bubbling
listener would never fire), uploaded to
`POST /api/terminal/paste-image` and the returned path is inserted into the
prompt — same behaviour as the desktop app, via the shared module
`core/terminal-paste-image.js` (spec: `docs/terminal.md`, section “Clipboard
image paste”). Several images in one clipboard become several shell-quoted
paths; dropping image files on the terminal works too. The menu also has a
**“Paste image”** button (`navigator.clipboard.read()`) for phones where
synthesising a paste event is not possible. Large text pastes work because the
backend pumps PTY input in chunks with backpressure.

## Clipboard copy (OSC 52)

Programs inside the PTY cannot touch the browser clipboard directly — they write the escape
sequence `ESC ] 52;c;<base64> (BEL|ST)` and expect the terminal emulator to do it. xterm.js
ignores OSC 52, so e.g. pi's mouse-selection copy flashed "Copied!" while nothing ever reached
the clipboard. `core/osc52-clipboard.js` taps the WebSocket stream (data still goes to xterm
untouched), decodes complete sequences — including ones split across chunks — and writes the
text via `navigator.clipboard` in secure contexts, falling back to a hidden textarea +
`document.execCommand('copy')` on plain-HTTP LAN. Only clipboard writes (`c`) are acted on;
queries and other targets are ignored. Both terminals share the module (desktop app included).

## Service worker

`sw.js` precaches the shell (page, manifest, css, js, icons; xterm vendor files were already
precached for the desktop app) and the navigate fallback serves the cached `/terminal` shell when
the NAS is unreachable — the page then shows its offline state (a PTY needs the network; there is
no offline mode beyond "page opens and says so").

## Status

- [x] Backend: `PROMPT_COMMAND` marker injection in `_build_env` + unit tests
- [x] Core: `desktopNotify` export in `notification-center.js`
- [x] Page: `terminal.html`, manifest, `terminal.css`, `terminal/terminal.js`, `terminal/completion.js`
- [x] Icons: `render_terminal` + generated PNGs
- [x] Wiring: public paths, serve routes, sw.js precache + navigate fallback
- [x] Tests: `tests/test_terminal_pwa.py` (E2E: page/manifest/login gate/admin card/tabs/login
      prompt/PTY round-trip/suggestions), `tests/test_terminal_complete.py` (completion + history
      API), `test_terminal.py` (env injection), `test_pwa_assets.py` (asset guards)
- [x] Tabs + terminal-native login (`login` target) + suggestion strip + recent-command history
      (EPIC #133, #134/#135/#136)
- [ ] Desktop window parity for command-finished alerts (deliberately desktop-only for now —
      the desktop app already shows status inline)