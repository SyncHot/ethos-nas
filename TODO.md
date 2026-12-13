# EthOS NAS — Master TODO

> **⚠️ Backlog migrated to Forgejo (2026-12-13).** Open work now lives as issues in
> `marcin/ethos-nas` (git.myserver.pl) — that tracker is the single backlog and work dashboard.
> This file is frozen: **closed-item history only** (one-line entries). Full detail of completed
> items lives in the private archive repository (`private-archive` remote, `SyncHot/ethosnas`).

## How to use

1. **Do not add open work here.** File a Forgejo issue first (Problem/Why, Scope in/out, acceptance
   checkboxes, File map), label it `feature` / `bug` / `task` (+ `blocked` when waiting), then implement.
2. Flow: no label = backlog → `in-progress` while implementing → `qa` for verification → close on
   push with `feat(<scope>): … (#N)` / `fix(<scope>): … (#N)`. A QA failure returns the issue to
   `in-progress` with a comment saying what failed.
3. Reference the issue **number** in commits and keep acceptance checkboxes updated as work lands.
4. This file is history — new closures go to Forgejo, not here. The old ID scheme (P2-02, Q-07…)
   survives inside each migrated issue's title.
5. Re-verify `path:line` anchors before acting — snapshots rot, code moves.

## Legend

| Symbol | Meaning |
|---|---|
| P0–P4 | security/data loss · correctness · architecture · UX · tests & CI |
| P5–P7 | ops · docs · feature roadmap |
| `S` / `M` / `L` / `XL` | <2 h / 1–2 days / 3–5 days / >1 week |

## Status

**Migrated 2026-12-13.** Every open item became a Forgejo issue in `marcin/ethos-nas`:
P2-02→#22 · P2-03→#23 · P2-04→#24 · P2-05→#25 · P2-06→#26 · P2-08→#27 · P2-13→#28 ·
P3-01→#29 · P3-03→#30 · P3-04→#31 · P3-05→#32 · P3-06→#33 · P3-10→#34 · P3-13→#35 ·
P4-07→#36 · P5-01→#37 · P5-11→#38 · P5-13→#39 · Q-02→#40 · Q-08→#41 · Q-06→#42 · Q-07→#43 ·
editor gaps→#44 · file-manager gaps→#45 · P7 roadmap→#46.
All P0 security/data-loss items remain closed; CI, lint, the test runner and atomic stores are in place.

---
# §1 · P0 — Security & data loss

### ☑ P0-01 · Require admin role on privileged endpoints — `M`

### ☑ P0-13 · Extend admin scope to the remaining privileged routers — `M`

### ☑ P0-02 · Replace prefix-matching `public_paths` with an exact allowlist — `S`

### ☑ P0-03 · Stop logging credentials — `S`

### ☑ P0-04 · Unify the user store (two divergent files, one wrong) — `M`

### ☑ P0-05 · Make CORS and JWT secret actually enforced — `S`

### ☑ P0-06 · Route `sync.py` and `file_ops.py` through the file role scope — `S`

### ☑ P0-07 · Remove the hardcoded password from tests and the test token — `S`

### ☑ P0-08 · Neutralize the three deprecated sudoers installers — `S`

### ☑ P0-09 · Stop leaking server paths from the public APK endpoint — `S`
> Re-audited for the public release: `/api/app/version` still returned an absolute path in `url`.
> It now returns an app-scoped `/api/app/download?app=…` URL and the APK is streamed by the router.

### ☑ P0-10 · Introduce `services/json_store.py` and migrate unsafe writers — `L`

### ☑ P0-11 · Bound unbounded stores and caches (disk-fill risk) — `M`

### ☑ P0-12 · Pin dependencies and add a lockfile — `S`

# §2 · P1 — Correctness & reliability

### ☑ P1-01 · Replace silent `except: pass` with logged failures — `M`

### ☑ P1-02 · Fix logging coverage and naming — `S`

### ☑ P1-03 · Remove the dead `ss | grep` port probe — `S`

### ☑ P1-04 · Stop blocking the event loop in the Samba router — `S`

### ☑ P1-05 · Move kanban store I/O off the event loop — `S`

### ☑ P1-06 · Register every background task so shutdown can cancel it — `M`

### ☑ P1-07 · Quarantine corrupt stores instead of silently resetting them — `S`

### ☑ P1-08 · Add pagination to unbounded list endpoints — `M`

### ☑ P1-10 · One error contract across the API — `M`

### ☑ P1-11 · Fix silent upload overwrite and abandoned chunks — `S`

### ☑ P1-12 · Don't block startup on download WAL replay — `S`

### ☑ P1-13 · Fix inverted toast arguments and the double badge writer — `S`

### ☑ P1-14 · Emit notifications from the remaining state-changing subsystems — `S`

### ☑ P1-15 · Extract OpenCV and yt-dlp out of the core venv — `L`
**Done** (`379c5e5`). `runtime: "venv"` packages with an offline wheelhouse, a private
per-package venv and a supervised loopback process. yt-dlp shipped as `ethos-music-engine`,
OpenCV as `ethos-media-enhance`; `music.py` and `files.py` call them through
`services/package_client.py` and fail closed with an install hint. `requirements.txt` lost
opencv-python-headless, yt-dlp and aiofiles. Spec: `docs/app-store.md`, `docs/packages.md`;
guard: `scripts/check_core_deps.py` (no allowlist left).

# §3 · P2 — Backend architecture & code health

> Routers are supposed to hold HTTP concerns; `backend/services/` holds logic. Today the split is
> inconsistent: only ~10 services exist while 8 routers exceed 800 lines. Each item below is a
> **mechanical move + tests**, not a rewrite. Do them one router per commit, with the router's test
> green before and after.

### ☑ P2-07 · Split `backup.py` (~1k) — `M`
**Problem.** A cron expression parser, the scheduler loop, rsync/docker backup executors and the restore
flow live in the router; the scheduler thread writes the same store as request handlers (P0-10).
**Evidence.** Extracted in `ed42acb`: `services/cron_utils.py`, `backup_store.py`, `backup_layout.py`,
`backup_engine.py`, `backup_docker.py`, `backup_remote.py`, `backup_jobs.py`, `backup_scheduler.py`,
`backup_models.py`; `backup.py` is 390 lines (CRUD/API only). Cron has a table-driven test in
`tests/test_backup_engine.py`.

### ☑ P2-09 · Schema versions + migrations for every store — `M`

### ☑ P2-10 · Consolidate configuration into `settings` — `S`

### ☑ P2-11 · Delete duplicate store implementations — `M`

### ☑ P2-12 · Enforce the router/service boundary with a lint check — `S`

# §4 · P3 — Frontend architecture, UX & accessibility

### ☑ P3-02 · Fix HTML escaping and remove the six local copies — `M`

### ☑ P3-07 · Window lifecycle: close hooks, per-window guards, no taskbar rebuild — `M`

### ☑ P3-08 · Harden `core/ws.js` and delete the per-app copies — `M`

### ☑ P3-09 · One shared, visibility-aware poller — `M`

### ☑ P3-11 · Accessibility pass — `M`

### ☑ P3-12 · Consistent loading, empty and error states — `S`

### ☑ P3-14 · Add a web app manifest + service worker — `S`

### ☑ P3-15 · Core app shell migration (Settings → every window) — `L`
**Problem.** Core apps invent their own chrome: top tab strips, `glass-card` grids, inline styles and
hardcoded colours, while package windows follow a strict 218 px rail shell. The same action looks
different in every window, and light mode only works through `!important` hacks in `index.html`.
**Evidence.** `frontend/static/apps/settings.js` (4 tabs, ~40 inline style attributes),
`storage.js`, `network.js`, `access-control.js`, `packages.js`, `logs.js` (injected `<style>`),
`share-links.js` (injected `<style>`), `overview.js`.
**Fix.** `frontend/static/css/ethos-ui.css` + `core/ui-shell.js`, documented in `docs/app-ui.md`
(rule `.github/instructions/app-ui.instructions.md`, skill `app-ui`). Migrate Settings first, then the
multi-section apps, then single-pane apps; Files/Terminal/Login keep their layouts.
**Progress.** Done in `e77ad04`: stylesheet, helper, doc, rule, skill and guard; Settings rebuilt around the
rail; Storage/Network/Security/Packages/Logs and all single-pane apps migrated; Login CSS moved out
of JS; legacy `glass-card`/`app-tab`/light-theme hacks deleted. The guard allowlist is empty.
**Done when.** `tests/test_app_ui.py` passes with an **empty** allowlist, `index.html` no longer needs
the `color:white` / `glass-card` light-theme hacks, and every app switches cleanly between themes.

### ☑ P4-01 · Delete `task.sh` and add a real runner — `S`

### ☑ P4-02 · Declare test dependencies — `S`

### ☑ P4-03 · CI workflow — `M`

### ☑ P4-04 · Lint/format config + pre-commit — `S`

### ☑ P4-05 · Close coverage on the 16 untested routers — `L`

### ☑ P4-06 · Stop tests from writing into production data — `S`

### ☑ P4-08 · `tests/test_security_invariants.py` — `S`

### ☑ P4-09 · `tests/test_stores.py` — `S`

### ☑ P0-14 · Migrate the remaining hand-rolled store writers — `M`

### ☑ P4-10 · Drop unused frontend tooling — `S`

# §6 · P5 — Ops, deployment & durability

### ☑ P5-02 · One launch path — `S`

### ☑ P5-03 · `docs/ops.md` runbook — `M`

### ☑ P5-04 · Backup & restore for `backend/data` — `M`

### ☑ P5-05 · Schema versioning + migration runner — `M`

### ☑ P5-06 · Log retention and rotation — `S`

### ☑ P5-07 · Retention jobs for caches and trash — `M`

### ☑ P5-08 · Add an app version + update check — `S`

### ☑ P5-09 · `/api/system/doctor` self-check — `S`

### ☑ P5-10 · Secret management — `S`

### ☑ P5-12 · Core update check + apply (signed release index) — `M`
**Problem.** A server could not learn that a newer EthOS release exists, let alone install it.
**Fix.** Signed `releases/index.json` (+`.sig`, offline Ed25519 key), `scripts/ethos-release publish|verify`,
`services/update_service.py` (fetch → verify → compare → cache → notify → 24 h loop), root helper
`deploy/ethos-update` (argument-free sudoers rule; verifies the index itself, `git reset --hard` + pip as
the repo owner, restart, 90 s health probe, auto-rollback), `GET /api/system/update`, `GET …/status`,
`POST …/check`, `POST …` (admin), Settings → System card with *Check for updates* / *Update now* +
progress + restart overlay. Spec: `docs/updates.md`.
**Verified.** `tests/test_update_service.py` 28/28, `tests/test_update_helper.py` 24/24, security
invariants + router smoke green.
**Not covered (new item).** Artifact/tarball installs; store migrations still need the pre-update
snapshot on rollback.

# §7 · P6 — Documentation

### ☑ P6-01 · Retire the empty `docs/todo.md` — `S`

### ☑ P6-02 · Reduce `docs/archive/todo-code-editor.md` to a pointer — `S`

### ☑ P6-03 · Fix the stale status blocks — `S`

### ☑ P6-04 · Document the 15 undocumented apps — `M`

### ☑ P6-05 · Correct `AGENTS.md` — `S`

### ☑ P6-06 · Architecture doc: router → service map + store catalog — `M`

### ☑ P6-07 · API conventions doc — `S`

### ☑ P6-08 · ADRs for irreversible decisions — `S`

# §8 · P7 — Feature roadmap / NAS parity

> Not defects. Ordered by value to a self-hosted NAS owner. Each entry states impact, effort and the
> prerequisite item, so it can be scheduled without further design work.

| # | Proposal | Why | Effort | Depends on |
|---|---|---|---|---|
| **F-01** | **Notification delivery: SMTP + webhook (Telegram/Discord)** | A NAS must tell you when a disk dies or a backup fails while you are not looking. The event bus already exists. | `S–M` | P1-14 |
| **F-02** | **TOTP 2FA + session/device management + API-key UI** | Single password over a possibly public port; API keys exist but have no management screen. | `M` | — |
| **F-03** | **Users & Groups: group membership + per-share permissions** | Account lifecycle and role management shipped in v2.7.0 (Settings → Users, `docs/user-management.md`). Still missing: Linux group management and a per-user share ACL editor (Shares keep Samba params only). | `M` | P0-01, P0-04 |
| **F-04** | **Storage health: mdadm RAID status + SMART self-tests + temperature history** | SMART trend alerts exist; RAID degradation (the actual data-loss event) is invisible. | `M` | — |
| **F-05** | **Snapshot browser (btrfs/zfs) + restore** | "I deleted the wrong folder" is the #1 home-NAS incident; trash covers only deletes. Detect FS support and hide when unavailable. | `L` | — |
| **F-06** | **UPS (NUT) integration + graceful shutdown + power schedule/WoL** | Unclean shutdown is how NAS filesystems die. | `M` | — |
| **F-07** | **Remote access: WireGuard UI, DDNS, reverse proxy + ACME** | Every DSM competitor ships QuickConnect; today remote access means port-forwarding the admin UI. WireGuard VPN shipped as the `ethos-vpn` package (core capability `net_admin`, `docs/vpn.md`); still missing: a built-in DDNS updater. | `L` | P0-05, F-02 |
| **F-08** | **Audit Log app** | `deletion_log.json` and login-failure parsing already exist, with no UI and no retention policy. | `S–M` | P0-11 |
| **F-09** | **Media: DLNA/UPnP server, subtitle auto-fetch, transcode presets** | Videos can stream but not serve a TV; subtitles are the most-requested gap. | `L` | P2-05 |
| **F-10** | **Photos: face clustering, AI tags, map view, permissioned shared albums** | GPS EXIF is already parsed; Haar cascades are already a dependency — clustering is the missing layer. | `L` | P2-02 |
| **F-11** | **Downloads: RSS feeds + rules, per-task speed limits, time scheduler** | **Done** (`81de7c4`, `048a8c5`): priority queue + reorder, daily start window (self re-arm), global/per-task token-bucket limits, RSS feeds with include/exclude rules, persisted dedupe and a manual run button. | `M` | P2-01 |
| **F-12** | **Global command palette (Ctrl+K)** | 32 apps is too many for a desktop icon grid; one search across files, apps and actions. | `M` | P3-03 |
| **F-13** | **Android ⇄ web parity matrix + CI check** | AGENTS.md mandates parity; nothing verifies it today. A table per app (screen → endpoint) plus a test that fails when an Android-only endpoint has no web caller. | `S` | P4-03 |
| **F-14** | **Recycle-bin retention policies + per-user storage quotas** | Trash is unbounded and invisible; quota reporting is table stakes for multi-user NAS. | `S–M` | P0-11 |
| **F-15** | **Mobile shell variant (card grid instead of floating windows)** | P3-13 makes the desktop shell usable; a dedicated mobile layout makes it good. | `L` | P3-13 |
| **F-16** | **Backup generations + retention** | **Done** (`ed42acb`): hardlink snapshots under `snapshots/<ts>/`, GFS 7/4/6 retention, legacy-layout migration, protected legacy copy. Packaged UI `backup-manager` 1.0.0. | `M` | P2-07 |
| **F-17** | **Backup verify + integrity manifest** | **Done** (`ed42acb`): atomic publish after `manifest.json`, quick verify after each run, deep checksum verify on demand, dry run; docker archives carry sha256 and are integrity-checked. | `M` | F-16 |
| **F-18** | **Backup cancel + missed-run catch-up** | **Done** (`ed42acb`): bounded queue, `POST /api/backup/cancel`, persisted `last_scheduled_at` and one catch-up after startup (24 h). Weekly digest via `emit_event`. | `S–M` | P2-07 |
| **F-19** | **Package dependency resolver** | **Done** (`379c5e5`): `requires` is installed depth-first before the target (cycle-checked, depth ≤ 5), `conflicts` blocks the install, and uninstalling a package other packages require is refused (409). | `M` | Package v2 |
| **F-20** | **Package key rotation + hosted repo** | Sources pin one key; add multiple keys/revocation, then an optional local repo upload UI. | `M` | Package v2 |
| **F-21** | **`vmm` — EthOS VM Manager package (NAS VM-manager parity)** | KVM/QEMU VMs, browser console, snapshots, clone, OVA export — the one appliance-class app with no EthOS equivalent. **1.0.0 shipped**: create/start/stop/shutdown, browser console, autostart, qcow2 disks on shares; `capabilities: ["kvm"]` gates the single `devices: ['/dev/kvm']` exception. Remaining (v1.1): port forwards, pause/resume, snapshots, clone, OVA export, stats charts. See [`docs/vmm.md`](docs/vmm.md). | `L` | `kvm` capability (done) |
| **F-22** | **Docker Engine provisioning — clean-VM verification + catalog rollout** | Engine status/install/restart and `system_requires` shipped (`docs/docker-manager.md`). Catalog rollout done (2.27.0): `validate_manifest` and `ethos-pack build` add `system_requires: ["docker"]` to every compose package automatically and the catalog is republished, so cards preflight the engine instead of failing in the start step. Remaining: verify `install.sh` + the UI flow on a clean Ubuntu VM. | `S` | — |
| **F-23** | **Auto-ban — temporary, escalating IP bans** | Shipped: native sweeper over failed logins (UFW block floods optional), `ufw insert 1` rules tagged `ethos-autoban`, 1 h → 24 h → 7 d escalation, allowlist + RFC1918/loopback/link-local/ULA/CGNAT/multicast protection, dry-run, caps, expiry/cooldown, notifications, new Auto-ban tab (`e884f8e`). Spec `docs/firewall-access-control.md`; tests `tests/test_autoban.py`. | `M` | — |

---

# §9 · Merged legacy backlog

> Absorbed from `docs/archive/todo-code-editor.md` and `docs/file-manager.md` (§backlog). Items that already
> shipped are ticked with the evidence — do not re-implement them.

**Landed.** `docs/adr/0001` no build step · `0002` JSON+SQLite · `0003` PAM+JWT (incl. the async-dependency rule) · `0004` ffmpeg pipeline.

### From the Code Editor backlog

- [x] **In-file find & replace (Ctrl+F)** — shipped (`docs/code-editor.md` Phase 13; Ctrl+F hint at `editor.js:859`). *Verify in the browser before closing.*
- [x] **Content search ("Find in Files")** — shipped (`/api/editor/search`, Phase 14).
- [x] **External-change detection on save** — shipped (save-conflict detection, Phase 14).
- [x] **Terminal theme follows the app theme** — shipped: `_termTheme()` reads the CSS variables and a
      MutationObserver re-themes every tab on theme switch.

### From the File Manager backlog

- [x] **Bulk trash as one background op** instead of N requests — shipped (`POST /api/files/trash/batch` + op polling, `DELETE /api/files/trash/items`, `DELETE /api/files/trash/all`; `d71a1ec`, `docs/file-manager.md` §5).

---

# §10 · Package QA follow-ups

Source: `docs/packages-qa.md` (sweep 2026-11-22, 25 packages @ `3e66992`, core 2.28.5).
Tools: `scripts/ethos-qa static|api`, `tests/test_packages_qa_ui.py`.

### ☑ Q-01 · Port collisions with host services — `S`
`ethos-git` 3000 → 3005 (`2186e5b`), `ethos-monitor` 3001 → 3091 and `ethos-rss` 8080 → 8085
(`3e66992`); containers keep their internal ports, only the published host port changed. `vmm` was a
tool false positive (its console is a container-only `"8094"` mapping, Docker picks the host port) —
`_ports()` now skips single-value and range mappings, and the sweep reports **no** port collision.
Rule for the future: venv/native services cannot be remapped, so they must never claim a common port.

### ☑ Q-03 · Stable test hooks on native windows — `S`
Measured with the rule from `package-ui/SKILL.md` (a `data-testid` *or* a stable action attribute):
`backup-manager` 8/8, `ethos-antivirus` 19/22, `vmm` 13/13, only `ethos-music` 0/6. Fixed in
`ethos-music` 1.0.3 (`db6df8f`): `em-nav-N`, `em-mini-*`, `em-fp-*`. Sweep and `ethos-qa` share the
same hook definition now.

### ☑ Q-04 · Move the Code Editor stylesheet out of the core — `L`
`ethos-editor` 1.0.2 (`74b56b4`) embeds the 804-line `.ed-*` block and injects it once per page
(`<style id="ethos-editor-styles">`); computed styles are unchanged and the shell lays out with the
core `<style>` disabled. Overlaps P3-04 (module split).

### ☑ Q-05 · One-line release notes — `S`
The newest changelog entry is what Package Center shows on an update; `vmm` (430 chars),
`ethos-books` (411), `download-manager` (346), `ethos-surveillance` (339) and `ethos-sync` (241)
buried it in prose. Compressed to one sentence each (`b1bc084`): vmm 1.2.1, ethos-books 1.2.1,
download-manager 1.1.1, ethos-surveillance 2.0.1, ethos-sync 1.0.2. `S17` now measures the newest
entry correctly (the first version reported the whole history as one entry) and treats a long
description as `info`, since only the catalog table truncates it.
