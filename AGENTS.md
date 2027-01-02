# AGENTS.md — EthOS NAS

Self-hosted NAS UI: FastAPI (Python 3.14, `.venv`) + vanilla ES modules, no build step. One process
serves the API (`/api/*`), WebSockets and the SPA.

## Commands (always use `.venv`)

| What | Command |
|---|---|
| Setup | `python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt` |
| Dev preview (optional) | `./start_server.sh` — binds **:9001**, `ETHOS_DATA_DIR=/tmp/ethos-dev-data`; local UI preview only, never part of the gate |
| Daemon | systemd `ethos-nas` — **no auto-reload**. Restart only via UI: Settings → Restart (`POST /api/system/restart`). Fallback: ask the user to run `sudo systemctl restart ethos-nas`. Logs: `journalctl -u ethos-nas -f` |
| QA VM gate (runtime changes) | `./scripts/qa-vm-run.sh [--filter <area> | --changed] [--print-filters]` — syncs HEAD to the `ethos-qa` VM, verifies `APP_VERSION`, runs tests on `:18190`, triages the log; `--wip` for uncommitted tree, `--no-sync` for current build, `--no-restart` for host-only tests |
| QA VM lifecycle / SSH | `./scripts/qa-vm-ctl.sh status\|health\|start\|stop\|restart\|restore\|ssh\|install-key\|setup\|preflight` — VMM state, bounded health check, snapshot restore, key-preferred SSH |
| Local pre-check | `.venv/bin/python run_tests.py --filter <area>` — boots its own instance on a free port + temp data dir; needs `ETHOS_TEST_PASSWORD`; fast iteration feedback only, never gate evidence |
| Packages QA | `.venv/bin/python scripts/ethos-qa static --repo ~/apps/compose/ethos-packages --live` · `tests/test_packages_qa_ui.py` — findings in `docs/packages-qa.md` |
| Health | `curl -sf http://localhost:9000/api/system/status` (HTTP 401 = up) |
| Swagger | http://localhost:9000/docs |

## Architecture

- `backend/main.py` — app init, JWT middleware, router mounting, SPA. Public paths are an **exact-path
  set**; never add a prefix (see `TODO.md` P0-02).
- `backend/config.py` — `settings` singleton. Read env vars **only here**.
- `backend/routers/` — one file per domain; most logic lives here today. Put **new** logic in
  `backend/services/` (services must not import routers — `scripts/check_boundaries.py`).
- State: JSON under `settings.DATA_DIR` via `services/json_store.py`.
- Frontend: `index.html` (Tailwind CDN + CSS variables) · `static/app.js` (bootstrap/wiring) ·
  `static/apps/<app>.js` (app code) · `static/core/` (`window-manager`, `api`, `ws`, `registry`,
  `upload-engine`, `modal`, `notification-center`, `package-ribbon`, `utils`) ·
  `static/{notes,videos,music,books,terminal}/` are the standalone PWA modules (`/notes`, `/videos`, `/music`, `/books`, `/terminal`) ·
  `static/css/{tokens,ribbon-host}.css` hold shared tokens and the right-edge ribbon layer. New app
  code never goes in `app.js`.
- Auth: PAM → JWT → `Authorization: Bearer` (also cookie, `?token=` for media and WebSockets).
- API changes follow `docs/api-conventions.md`.
- Docker compose projects must be named `ethos-<name>` so labels in `.env` match.

## Hard rules

**AuthZ.** Every `/api/*` requires a JWT except the exact `public_paths` set. `user` ≠ admin:
privileged routers use `require_admin` / `require_role` (`routers/auth.py`).

**Paths.** Filesystem endpoints mount `path_scope.scope_request` and pass every path through
`path_scope.sanitize()`; admins keep full access, every other account is limited to its **own home**
plus `/mnt` and `/media`, and `<DATA_DIR>` is never user-facing. `scope_request` must stay
`async def`. Background workers use `path_scope.system_scope()` (or `sanitize_for`). File ops run as
the `ethos-nas` service user (see `docs/service-user.md`) — surface the
403 `detail`, not a bare status. Subprocess: argument lists only, never `shell=True`. docker-py is
synchronous → always `asyncio.to_thread()`.

**Logging.** Every module gets a child logger: `logging.getLogger("ethos-nas.routers.<name>")` or
`"ethos-nas.services.<name>"`. Every failure path logs (`logger.error(..., exc_info=True)`); never
`except Exception: pass` without a comment. INFO+ records land in `<DATA_DIR>/logs/events.jsonl`
(ring 5000, rotated 5 × 1 MiB) through `services/log_service.py` — no second log store or file
(spec: `docs/logs.md`; rule: `.github/instructions/logging.instructions.md`; guard:
`tests/test_logging_ui.py`). Verify with `GET /api/logs?limit=20` (admin; the legacy
`/api/logs/app` alias still works). Frontend apps report through `core/logger.js` and read through
`core/log-stream.js`; native packages use `ctx.log` / `ctx.logger`. Never log secrets, tokens or
request bodies with credentials.

**Stores.** Use `json_store.get(path, default, version=N, migrate=...)` and `.load()` / `.save()` /
`.update()`. No `json.dump(` in routers, no plain `write_text` for state, no unbounded lists.

**Core vs packages — thin core / self-contained packages.** Keep `ethos-nas` core as thin as
possible; everything app-specific lives in `ethos-packages` — UI, backend/engine service, private
venv/wheels, package-specific state/automation and host tools (`system_requires`). Do not grow
core with a package-specific router, endpoint, state store, dependency or baseline apt tool for a
single package; a core API addition must be security-owned or genuinely shared/generic. Heavy,
feature-only dependencies never enter `requirements.txt` and are never imported by `backend/**` —
a package owns them in its private venv and the core talks to it over loopback
(`runtime: "venv"`, spec `docs/packages.md`, boundary `docs/app-store.md`). Shell out to packages,
never `import` them. Guard: `scripts/check_core_deps.py`.

**Host dependencies.** Only `system_requires` (registry `services/system_deps.py`) may install OS
software, and only through the root-owned helpers (`ethos-docker-install`, `ethos-system-deps`) with
their exact sudoers rules. Install records ownership; uninstall removes a requirement only when no
installed package needs it and EthOS installed it. Never add a broad `apt` sudoers rule, never run
`apt` from a package, never auto-remove `docker`. Verify with `tests/test_system_deps*.py`.

**Notifications.** One global system (spec: `docs/notifications.md`; rules:
`.github/instructions/notifications.instructions.md`). Backend publishes with
`emit_event(kind, title, message, source=..., action=..., dedupe_key=...)`; pass `users=[…]` to
notify named accounts, omit it for a broadcast. The frontend calls
`notify({kind, title, message, action})` (legacy `addNotification(msg, type)` still works).
`core/notification-center.js` owns the toasts, the right-edge sheet and the bell badge —
**apps and packages must not build their own toast, panel, badge or event history**
(`tests/test_notification_ui.py`). Native packages use `ctx.notifications.{toast,emit,open}`.
Web Push permission (for example Sticky Notes reminders) goes through
`requestNotificationPermission()` in `core/notification-center.js`; the service worker owns the
`push` / `notificationclick` handlers, and no app or package touches the `Notification` API.

**Sharing.** Cross-account access exists only as an explicit view-only grant in
`<DATA_DIR>/sharing.json`, managed by `services/sharing_service.py` and exposed at `/api/sharing`.
Read-only endpoints use `path_scope.sanitize_read`; every write uses `sanitize`, so a received
share can never become write access. Never add a per-app share store, never share `<DATA_DIR>`, and
never expose Photos Private/encrypted items. Spec `docs/sharing.md`; guard
`tests/test_sharing_api.py` + `tests/test_path_scope_sharing.py`.

**Progress.** Long-running actions (uploads, copy/move, delete/trash, package/engine installs) report
through `core/progress.js` — `startTask` → `update`/`finish`. No bespoke progress cards or panels in
apps; finished rows persist until cleared. See `.github/instructions/frontend.instructions.md` and
`docs/progress-ui.md`.

**App windows.** Every core app uses the shared shell — `mountShell()` from `core/ui-shell.js` plus
the `.ui-*` classes in `frontend/static/css/ethos-ui.css` — with the same metrics as the native
package windows (218 px text-only rail, 24/28/32 main padding, 15 px panels, 11 px tables, tags,
status pill, both themes). No `<style>` injection, no hardcoded colours, no `.glass-card`/`.app-tab`
in apps. Files, Terminal and Login are the only documented layout exceptions. Spec
`docs/app-ui.md`; rule `.github/instructions/app-ui.instructions.md`; skill `app-ui`; guard
`tests/test_app_ui.py`.

**Package ribbon.** A pinned native package may declare `ui.ribbon = {entry, title}`. The core
mounts exactly one ribbon in `#ethos-ribbon-host` through `core/package-ribbon.js` (z 950, hidden
below 900 px) and calls the entry's `mount(host, ctx)`; the package owns all visuals and must not
build its own fixed right-edge host. `ctx.setDesktopGutter(44)` shifts the desktop icon grid
(`--desktop-right-gutter`). Spec `docs/sticky-notes.md`, `docs/packages.md`; guard
`tests/test_package_ribbon.py`.

**PWA.** The desktop shell and the five standalone phone apps — `/notes`, `/videos`, `/music`,
`/books`, `/terminal` — share `frontend/sw.js`. `/manifest*.webmanifest`, `/sw.js`, `/notes`,
`/videos`, `/music`, `/books`, `/terminal` (each also with a trailing slash) are **exact** public
paths; the worker is network-first, never caches `/api/*`, owns `push`/`notificationclick` for
package reminders and precaches each standalone page's whole module graph (core modules included)
so an installed app can open offline. API calls still require a JWT. Specs `docs/notes-pwa.md`,
`docs/videos-pwa.md`, `docs/music-pwa.md`, `docs/books-pwa.md`, `docs/terminal-pwa.md`; guards
`tests/test_pwa_assets.py`, `tests/test_notes_pwa.py`, `tests/test_music_pwa.py`,
`tests/test_books_pwa.py`, `tests/test_terminal_pwa.py`.

**PWA media CSP (hard rule).** PWA pages are served with a `Content-Security-Policy` whose
`media-src` is `'self' blob: http://localhost:* http://127.0.0.1:*` (`backend/main.py`). Never return
a raw `http(s)://` URL from `playSrc` or any media-source helper — the browser blocks
`<audio src="https://…">`. Route external audio (podcast enclosures, shared audio) through the
same-origin proxy `/api/music/episode-audio?url=…&token=…` (SSRF-guarded, Range); YouTube tracks use
`/api/music/stream`, downloaded copies use `blob:`. Do not widen CSP with `https:`. Guard:
`tests/test_music_play_src.py`; spec/troubleshooting: `docs/music-pwa.md#troubleshooting--maintenance`.

**YouTube extraction / yt-dlp.** Search, stream resolution and downloads are delegated to the
packages `ethos-music-engine` (port 8096) and `ethos-download-engine` (port 8103); yt-dlp lives only
in their private venvs (never `requirements.txt`). When a searched track fails with
`Sign in to confirm you're not a bot` / `music stream resolve failed`, the engine either has a stale
yt-dlp **or lacks the EJS solver**: with yt-dlp 2026.12+ the bot-check persists even on the latest
extractor unless `yt-dlp-ejs` is shipped as a pinned wheel, a JS runtime is available (Node at
`/usr/local/bin/node` → `js_runtimes`), and the `web_music` → `web_embedded` player clients are tried
first (the default `tv_samsung`/`visionos` clients answer `LOGIN_REQUIRED`). Update both yt-dlp and
`yt-dlp-ejs` in **both** engines in `ethos-packages` (shared pin + wheel URL/sha256, guard
`ethos-packages/tests/test_ytdlp_version_sync.py` and `ethos-*-engine/tests/test_youtube_ejs.py`;
runbook `ethos-packages/AGENTS.md` → “yt-dlp pin”), publish releases, then the operator updates both
in Package Center. There is no Settings toggle or auto-updater; `GET 127.0.0.1:8096/health` reports
the live engine version.

**Updates.** Core releases ship a **signed** `releases/index.json` + `.sig`, produced only by
`scripts/ethos-release publish` (offline Ed25519 key at `~/.ethos-pack/ethos-packages/repo.key`, public
half pinned in `backend/config.py` and `setup_scripts/setup_service.sh`). Bump `APP_VERSION` for any
user-visible change; publish **after** the code commit is pushed; commit the index separately and push.
Servers apply it through the argument-free root helper `deploy/ethos-update` (verifies the index itself,
`git reset --hard` + pip as the repo owner, restart, 90 s health probe, auto-rollback). Never hand-edit
the index, never commit the key, never let the API pass the helper a URL/ref/command. Spec
`docs/updates.md`; skill `release-core-update`; guard `tests/test_update_helper.py`.

## Skills — load before working

Procedures live in `.github/skills/<name>/SKILL.md` — **read that path directly**; it always works.
Pi also discovers them by name through the `.agents/skills → ../.github/skills` symlink. A skill
name that does not resolve means the file was renamed: fix the table, do not guess.

`.github/instructions/*.md` are VS Code Copilot rules (`applyTo` globs). Pi does **not** load them;
`AGENTS.md` is canonical and the two are kept in sync by hand — when they disagree, this file wins.
The full flow (ticket → skill → gate → push → release → QA VM) is written down once in
`docs/development-flow.md`.

| Task | Skill |
|---|---|
| New/changed endpoint or `/api` domain | `add-api-endpoint` |
| WebSocket (`/ws/*`, codes, reconnect) | `ws-endpoint` |
| JSON persistence, schema, migration | `state-store` |
| Desktop app / window / icons / XSS | `frontend-app` |
| App window layout / styling / design system | `app-ui` |
| Notifications (toast, sheet, package contract) | `notification-ui` |
| Logs (source, viewer, `ctx.log`, retention) | `logging-ui` |
| Packages package, manifest, compose, signing | `add-package` |
| Tests (API, security, Playwright) | `add-test` |
| Test passes locally but fails on the VM (fixtures, CSP, self-spawn) | `test-vm-portability` |
| Pre-commit verification | `verify-changes` |
| Legacy TODO.md / archive history lookup | `todo-item` |
| Forgejo issue — implement #N or triage open issues | `work-issue` (global skill) |
| Autonomous batch — one ticket at a time, direct implementation | `work-issue` (global skill, Mode F/G) |
| Safe EthOS diagnostics — tickets/API/logs/QA VM | `ethos-dev-diagnostics` (global skill) |
| Forgejo token access outside MCP (HTTPS push, API) | `git-myserver` |
| New feature plan doc | `feature-doc` |
| Android APK release | `release-android-apk` |
| Cut/publish a core release now (bump + signed index) | `release` |
| QA VM — sync code, run tests, lifecycle (`scripts/qa-vm-run.sh`) | `qa-vm` |
| Every push → version bump, CHANGELOG, tag `vX.Y.Z` | `release-tag-changelog` |
| Core version release / updater change | `release-core-update` |
| Backend security audit | `security-invariant-review` |
| Find the spec, guard test and skill for a domain | `docs-map` |

## Workflow

- **Server restarts:** the QA VM's `ethos-nas` service (and the VM itself) may be restarted freely —
  pre-authorized by the user. The **production** service on :9000 is never restarted by the agent —
  ask the user (UI: Settings → Restart, or terminal).
- **Git:** after each finished task, commit and push: `feat(<scope>): …` / `fix(<scope>): …`.
  Push to **both** remotes — `origin` (Forgejo) **and** `github` (GitHub mirror), branches
  and tags included. Every push of runtime changes then goes through `release-tag-changelog`:
  bump `APP_VERSION`, add the `CHANGELOG.md` section, publish the signed index, tag `vX.Y.Z`.
  Docs-only pushes keep the version.
- **Backlog:** Forgejo issues (`marcin/ethos-nas`) are the backlog and work dashboard — file a
  ticket *before* implementing (ticket-first workflow, global AGENTS.md; skill `work-issue`).
  Flow labels: no label = backlog → `in-progress` → `qa` → close on push; QA failure returns the
  issue to `in-progress`. **Claim `in-progress` immediately** — before validation, exploration or
  coding; it is the durable resume marker if a session is lost. **An issue already labeled
  `in-progress` is where work starts:** announce it (`wznawiam #N`), state where it stopped, and
  continue — no new task, no new ticket, while it is open. Several `in-progress` issues mean pick
  the most recently updated or ask; `qa` issues get closed or fixed first. Only an explicit user
  override (`na razie zostaw #N`) or a hotfix for a broken appliance may push it aside.
  Routine ticket reads use the compact `tickets` CLI; writes use Forgejo MCP (`load_tool_area` at
  session start and again after compaction / missing-tool error); never `delete_issue`; check open
  dependencies before closing. Autonomous batches implement tickets directly, one at a time (no
  orchestrator — `ticket-loop` was removed 2026-12-28; stop only on a true hard blocker:
  partial/blocked, timeout, dirty tree, production restart, missing secret, or a destructive change). Autonomous workers resolve safe decisions from docs/tests/conventions and
  must NOT end with owner-side `Remaining:` for work they can do themselves. `TODO.md` is frozen
  closed-item history only; full text
  of completed items is in the private archive repo (`git log private-archive/master`).
- **Features:** create `docs/<feature>.md` with plan + file map + status checkboxes, update as work lands.
- **Android:** any change in `ethos-moments` / `ethos-video` requires bumping
  `versionCode`, running `./build.sh`, verifying `/api/app/version?app=<app>` and mirroring the feature
  on the web — use `release-android-apk`. `ethos-music` is **retired**: the phone client is the
  `/music` PWA, and `backend/routers/updates.py` answers 404 for `app=music` (spec
  `docs/music-pwa.md`). Never resurrect the Music APK.
- **Parity:** every user-facing feature of a phone client must exist in its counterpart — the
  Android APKs (`ethos-moments`, `ethos-video`) and the core PWAs (`/notes`, `/videos`, `/music`);
  report the parity check. The surface × feature map is `docs/parity-matrix.md`; CI enforces it
  against the live endpoint inventory (`scripts/check_parity_matrix.py`) — a new endpoint in a
  parity domain without a matrix update fails the build.
- **QA order:** UI first (Playwright against the QA VM — see `docs/vm-testing.md`, skill `qa-vm`),
  then API. Native package apps open as `openApp('pkg-<package_id>')`.
- **Parity tickets (gap-analysis 2026-12-28 — epics #644, #646–#653 + children):** mandatory QA VM
  gate with full UI click-through (every button/dialog/flow/state; zero JS errors, zero error
  notifications in the Notification Center, no `error` log entries during the flow), consistent
  EthOS shell UI in both themes and a simple-to-use bar. Logs are part of QA: read the Logs app /
  `journalctl -u ethos-nas` / container logs during and after the click-through, fix every error and
  iterate until the feature is polished in every detail — close only with clean logs and no rough
  edges left. Two-machine features (replication, twin, sync, federation, A/B…) are tested on a
  second VM created via the VMM API on qwen4 (`http://127.0.0.1:8095`, separate host ports — never
  touch 18190–18194). Full rule: global AGENTS.md → "Parity / gap-analysis tickets (2026-12-28)".
- **QA gates happen on the QA VM — production is update-only.** Verification and gate evidence
  (test suites, Playwright UI runs, isolated experiments) target the QA VM (`ethos-qa`, host ports
  18190/18191; credentials in `~/.config/ethos/test-password.env`; procedure: skill `qa-vm`, spec
  `docs/vm-testing.md`). **Host rule:** everything (code/tests, QA VM, Playwright) runs
  only on qwen4 `192.168.50.119` and its QA VM `vm-0fe778`; never on the NAS `192.168.50.215` — its
  local `ethos-vmm` is NOT the QA VM, and `scripts/qa-vm-*.sh` refuse to run elsewhere with
  localhost targets (issue #226). A local throwaway instance (`run_tests.py`, `./start_server.sh` :9001) is
  allowed for fast iteration only and is never gate evidence (tiers: `docs/development-flow.md` §4). SSH user is **`qa`** on port **18191** (`qa@localhost:18191`); the key file
  `~/.ssh/ethos-qa` is not a username — never use `ethos-qa@...`. Prefer `scripts/qa-vm-ctl.sh ssh`
  or `ssh -i ~/.ssh/ethos-qa -o BatchMode=yes qa@localhost -p 18191`. Never pass the test password
  in argv (`sshpass -p`); use `sshpass -e`, the dedicated SSH key (`~/.ssh/ethos-qa`), or
  `scripts/qa-vm-ctl.sh`. Never develop, test, or restart against production (`:9000` /
  `nas.myserver.pl`) — it is a live appliance the user runs. **The user applies production updates
  themselves** (core update via `deploy/ethos-update` / Settings → Update, packages via Package
  Center); the agent prepares and publishes releases but never installs them on production.
- **QA VM gate (mandatory for runtime changes):** before pushing/releasing anything that ships to
  production, verify VM health (`./scripts/qa-vm-ctl.sh status` / `health`), sync the candidate tree
  to the QA VM per `docs/vm-testing.md`. Runs are serialized with a host lock (`qa-vm-run.sh`); never
  run two suites/Playwright sessions against the single QA VM at once, and avoid parallel heavy
  `pi`/LSP work while a suite runs (2-vCPU guest + PAM login slows badly under host load). Run
  targeted tests by changed paths first
  (`--wip --changed --print-filters` to review selection) and the relevant tests there (Playwright
  UI tests included). **Two-tier QA gate:** level 1 (blocking per ticket) is the synced
  `--wip --changed` selection plus its guard/smoke tests; level 2 (full 224-file suite, ~20 min) runs
  nightly via the host timer (`~/.pi/agent/bin/qa-nightly`) and can be disabled with the toggle in
  the qwen4 monitor (`http://192.168.50.119:8090/`). Agents do not run the full suite per ticket;
  run it manually only for a risky cross-cutting change or before an explicit release request.
  `APP_VERSION` must match, keep one evidence record (command/log/triage) per ticket, bounded
  timeout, no `sleep` polling and no `| tail` masking exit code. Use `sshpass -e` or the SSH key
  helper — never `sshpass -p`.
  Local isolated-instance runs are only a quick pre-check, not the gate. **Every runtime change
  needs the VM gate**, not only system-level ones — the VM is the only environment matching
  production (real `ethos-nas` service user, PAM stack, systemd unit, ACLs). System-level changes
  (PAM/auth, service user/ACL, systemd/restart, root helpers/sudoers, host deps/packages/docker,
  firewall/network) are **VM-only**: never exercise them against host paths. Pure app logic (routers,
  stores, JS/escaping, service logic) may be iterated locally but still gets the VM gate before push.
  Docs-only/CI-only changes skip the VM. If the VM is wedged, recover with
  `scripts/qa-vm-ctl.sh stop/start/restore` and re-apply `qa` UMask/packages.
- **Done:** `verify-changes` green, QA VM run reported for runtime changes, server up on :9000
  (401 health check), changed files listed. `.githooks/pre-commit` (installed with
  `git config core.hooksPath .githooks`) runs the cheap half of the gate on every commit — passing it
  is not verification.
- **Scope:** small focused changes; no unrelated refactors; ask when ambiguous.
- **Autonomy:** don't ask the user to run commands you can run yourself; ask only when ambiguous, risky,
  or inherently manual (sudo, UI restart). **Autonomous mode (Mode F/G, `/work-autonomously`)
  is fully autonomous — user invocation is full authorization:** never ask for
  approval/spot-check and never leave `Remaining:` for owner-side work (tests, QA VM/Playwright,
  commit, push, release/tag, ticket updates/close) — do it yourself. `BLOCKER(owner)`/`blocked` only
  for true hard blockers: production :9000 restart/update, missing secret, destructive/irreversible
  change, or directly contradictory requirements.


## i18n policy (en/pl — mandatory for new tickets)

- EthOS UI ships `en` (default/fallback) + `pl`; adding a locale is data-only via
  `frontend/static/locales/index.json` + a catalog file (no code change). Spec: `docs/i18n.md`.
- **Every new ticket/change touching user-visible UI** must include i18n acceptance criteria:
  all visible strings, aria/placeholder/empty/loading/error states use `t()`/`tp()` (packages:
  `ctx.t`/`ctx.tp`), keys added to both `en.json` and `pl.json` with matching placeholders and
  plural families, and a real behavioral/Playwright test proving `en` unchanged + `pl` applied.
- Mandatory guard: `python scripts/check_i18n.py` (CI `fast` + `scripts/ci_fast.sh`). New native
  packages require `i18n.catalogs` + `i18n.metadata.pl` in `manifest.json` (files listed in
  `files[]`); packages guard `tests/test_package_i18n.py` enforces it and rejects new native
  packages without i18n. Legacy allowlist shrinks with each package migration ticket.
- Never log missing translations with `console.*` — `core/i18n.js` uses `core/logger.js`.
- Language preference lives at `GET/POST /api/system/user-preferences`; available locales are
  read from `locales/index.json` (never glob `*.json`, which would treat `index.json` as a locale).

## Autonomous Execution Rules
- **NEVER ask clarifying questions.** If a ticket is ambiguous, choose the simplest, most standard implementation that fits the existing codebase architecture and proceed.
- **Work loop:** Read the assigned Forgejo issue -> create a new branch (`fix/issue-<id>` or `feat/issue-<id>`) -> implement changes -> run existing tests and linters -> fix any failures -> commit and push -> open a Pull Request referencing `Closes #<id>`.
- **Self-resolution:** If tests fail or you hit an error, debug and retry up to 5 times before leaving a comment on the issue explaining the blocker and moving on.

- **Merge policy:** After tests/linters pass and QA VM gate is green, merge the PR to `master` immediately and push both remotes. Do not leave PRs open.

- **Release after tests:** When runtime changes pass QA VM gate, run `scripts/ethos-release publish`, commit the signed index, push both remotes, and tag `vX.Y.Z` via `release-tag-changelog` workflow.

