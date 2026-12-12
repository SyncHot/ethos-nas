# Code Editor PWA (`/editor`) — phone surface with full desktop parity

Installable web app that mirrors the **ethos-editor** desktop package on a phone: projects, file
tree, tabs, CodeMirror editing with save, find/replace, find-in-files, outline, quick open, command
palette, go-to-definition, the full Source Control panel (status, hunks, commit, sync, branches,
remotes, stash, merge, diff view) and the bottom panel (terminal, Problems, CHAT). Same account and
the same server-side state as the desktop window — recents, git repos and files are shared through
the NAS APIs, so nothing is duplicated on the server.

Spec of the desktop app: [`docs/code-editor.md`](code-editor.md) (Phases 1–19 = the parity catalog).
Shared PWA plumbing (one root worker; `/notes` `/videos` `/music` `/books` `/terminal` are the other
surfaces): `docs/notes-pwa.md`, `docs/books-pwa.md`.

- URL: `/editor` (and `/editor/`)
- Manifest: `/manifest-editor.webmanifest` (`id`/`scope`/`start_url` = `/editor`)
- Service worker: `/sw.js` (scope `/`), shell cache `ethos-shell-v14`
- API: the **core** routers — `/api/editor/*` (projects, search, definition, git) and
  `/api/files/*` (list, content, raw, ops). No package proxy needed: the editor backend already
  lives in core (`backend/routers/editor.py`).

## Why a separate page (and why a port, not a package shim)

The desktop shell is a window manager; the editor package renders inside an `pkg-ethos-editor`
window and talks to a `_ctx` runtime that only exists there. A PWA needs its own installable
document, reachable before sign-in, with a service-worker scope of its own — a package-served page
under `/api/packages/…` can never be installed (same reasoning as `docs/books-pwa.md`).

Decision: **port the UI into core** (`frontend/static/editor/*.js`, ES modules) against the same
HTTP APIs the package uses. The desktop package stays untouched; both clients share state through
the NAS (the pattern of `/music` and `/books`). Loading the package's `app.js` through a `_ctx`
shim was rejected: it would require the package to be installed, couple core to another repo's
runtime contract, and break the "core never imports package code" boundary.

CodeMirror is already vendored in core (`frontend/static/vendor/codemirror/`, the same copy the
desktop shell links from `index.html`), so the port reuses it as-is — no new vendor dependency.

## Routes and auth

`/editor`, `/editor/` and `/manifest-editor.webmanifest` are **exact** public paths in
`backend/main.py` (never a prefix — see the `public_paths` note in `AGENTS.md`). Everything else
needs the normal desktop JWT:

- the page reads `localStorage.token` (an existing desktop session is reused) or shows its own
  sign-in card and posts `/api/auth/login`;
- every call goes through `frontend/static/editor/api.js` (a thin wrapper over `core/api.js`
  helpers) with `Authorization: Bearer`;
- file bytes for preview/raw use `/api/files/raw?path=…&token=` (media elements cannot send headers);
- **install needs HTTPS** (secure context): open the page on the NAS hostname with TLS (or
  `localhost`). Plain `http://192.168.x.x:9000/editor` still works online, but no service worker,
  no offline start and no install prompt.

## Phone adaptations (parity ≠ pixel clone)

The desktop window keeps its exact layout; the PWA keeps the **feature set** and the VS Code Dark+
look, adapted to a phone:

| Desktop | PWA |
|---|---|
| Window manager chrome (title bar, taskbar) | none — the page *is* the app |
| Menu bar (File/Edit/View/…) | `⋯` overflow menu with the same commands |
| Activity bar + resizable sidebar | left rail; sidebar opens as a slide-over drawer |
| Bottom panel (terminal/Problems/CHAT) | collapsible sheet above the status bar |
| Mouse context menus | long-press / `⋯` row buttons |
| Keyboard shortcuts (Ctrl+S, Ctrl+Shift+P…) | kept for external keyboards; touch buttons cover everything |
| Themes (Dark+/Light+) | Dark+ only for now (the desktop editor is hardcoded Dark+; TODO.md P3 backlog has the light-theme decision) |

## Offline

Phase 1 is **online-only** like the first `/music` iteration: the shell precaches and opens
offline, but editing needs the NAS. Offline editing (open files in IndexedDB, queue changes, sync
on reconnect, conflict prompt) is a deliberately separate follow-up — tracked in `TODO.md`.

## Plan — phases

- [x] **Phase 0 — Plumbing**: public paths + routes (`backend/main.py`), `manifest-editor.webmanifest`,
      icons (from the package's `icon.svg`), `frontend/static/css/editor.css` (the `.ed-*` block
      extracted from `index.html` + phone additions), `editor.html` skeleton, `sw.js` precache +
      navigate fallback + cache bump, login bootstrap (`static/editor/api.js`, `editor.js`).
- [ ] **Phase 1 — Workbench core**: welcome screen + recent projects, new project (optional git
      init), clone repo, open project; file tree (lazy load, icons/badges, context menu: new
      file/folder, rename, delete); tabs (open/close/dirty, close guard, breadcrumbs, reveal in
      tree); CodeMirror mount with mode detection + language menu; load/save (`PUT
      /api/files/content`), save-all, CRLF handling; status bar (cursor pos, language, indent);
      word wrap toggle; font zoom.
- [ ] **Phase 2 — Navigation & search**: in-file find/replace; Find-in-Files view
      (`/api/editor/search`); Outline view (symbols); Quick Open; Command Palette; Go to
      Definition (`/api/editor/definition`, tap-hold/F12); Markdown preview toggle.
- [ ] **Phase 3 — Source Control core**: status list, stage/unstage (+ per-hunk), Stage All,
      commit message box, sync (pull/push/fetch), discard, history log; diff view with gutter
      markers (`_parseUnifiedDiff` port), Compare with HEAD.
- [ ] **Phase 4 — Source Control pro + settings**: branches (list/checkout/new/rename/delete/
      upstream), remotes (add/remove/set-url), stash (save/apply/pop/drop/clear), merge/abort,
      branch menu; editor settings dialog (indent, tab size); shortcuts modal; about.
- [ ] **Phase 5 — Bottom panel**: embedded terminal (xterm + `/ws/terminal/{target}`, session
      list, cwd sync), Problems tab, CHAT tab (agent PTY), maximize sheet.
- [ ] **Phase 6 — Guards & docs**: `tests/test_editor_pwa.py` (public paths exact-set, manifest
      fields, sw entries, page served, API authz), parity report vs `docs/code-editor.md`,
      `TODO.md` offline-editing item.
- [ ] **Phase 7 — Release**: version bump + CHANGELOG + signed index + tag, push to both remotes.

## File map

| File | Role | Phase |
|---|---|---|
| `backend/main.py` | public paths + `/editor`, `/editor/`, manifest routes | 0 |
| `frontend/editor.html` | standalone page: login card + app shell containers | 0 |
| `frontend/manifest-editor.webmanifest` | install manifest | 0 |
| `frontend/static/icons/editor-*.png` | 192/512/maskable/apple-touch icons | 0 |
| `frontend/static/css/editor.css` | `.ed-*` styles (extracted from `index.html`) + phone layout | 0–5 |
| `frontend/sw.js` | precache entries, navigate fallback, cache bump | 0 |
| `frontend/static/editor/api.js` | JWT fetch wrapper for `/api/editor` + `/api/files` | 0 |
| `frontend/static/editor/editor.js` | bootstrap: token check, login, shell wiring | 0 |
| `frontend/static/editor/state.js` | project/tab/settings state | 1 |
| `frontend/static/editor/tree.js` | explorer tree + CRUD + context menu | 1 |
| `frontend/static/editor/tabs.js` | tab bar + breadcrumbs | 1 |
| `frontend/static/editor/cm.js` | CodeMirror mount, modes, save, wrap, zoom | 1 |
| `frontend/static/editor/search.js` | find/replace + find-in-files | 2 |
| `frontend/static/editor/outline.js` | symbol outline | 2 |
| `frontend/static/editor/nav.js` | quick open + command palette + definition | 2 |
| `frontend/static/editor/scm.js` | SCM status/stage/commit/sync/discard/log | 3 |
| `frontend/static/editor/diff.js` | diff parse, markers, compare-with-HEAD, diff view | 3 |
| `frontend/static/editor/scm-refs.js` | branches/remotes/stash/merge | 4 |
| `frontend/static/editor/settings.js` | settings dialog, shortcuts, about, overflow menu | 4 |
| `frontend/static/editor/panel.js` | bottom panel: terminal/Problems/CHAT | 5 |
| `tests/test_editor_pwa.py` | guards | 6 |

## Verification per phase

- Isolated instance (`ETHOS_PORT=9002 ETHOS_DATA_DIR=/tmp/ethos-editor-pwa-data`) — never prod.
- `curl -sf http://localhost:9002/api/system/status` → 401 = up; `/editor` and the manifest are
  public (200 without a token); `/api/editor/*` still 401 without one.
- `.venv/bin/python run_tests.py` green; `scripts/check_boundaries.py` + `check_core_deps.py` green.
- Browser pass on the isolated instance for every phase that touches UI.
