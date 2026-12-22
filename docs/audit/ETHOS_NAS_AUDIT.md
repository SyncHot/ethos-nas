# EthOS-NAS — Deep System Audit (v2.56.0, commit 633f90a)

Date: 2026-12-10 · Auditor mode: read-only inspection + live baseline measurement.
Stability re-audit (§7) and test-gap analysis (§8): 2026-12-15, v2.56.40 — Phase 8 / issue #12, Phase 7 / issue #16.
No production code, schema, config or service state was modified. No secrets are printed in this report.

Companion documents:

- `SECURITY_FINDINGS.md` — threat-oriented findings with evidence and regression tests
- `PERFORMANCE_FINDINGS.md` — backend/DB/frontend/resource analysis + measured baseline
- `ARCHITECTURE_RECOMMENDATIONS.md` — core/package separation, module health, config
- `OPTIMIZATION_ROADMAP.md` — prioritized P0–P3 plan (awaits approval; nothing implemented)

---

## 1. Executive summary

EthOS-NAS is in markedly better shape than a typical hobby NAS stack. The audit
confirmed that most of the classic failure classes are already engineered out:

- **Path scoping** (`backend/services/path_scope.py`) is centralized, symlink-aware,
  fail-closed, and used consistently by every filesystem router; `sanitize` (write)
  vs `sanitize_read` (share-aware read) vs `sanitize_for` (public links/background)
  is a genuinely sound design.
- **State writes** go through `services/json_store.py` (temp file + fsync +
  `os.replace`, bounded stores, corrupt-store quarantine).
- **Subprocess discipline** holds: zero `shell=True` in core, argument lists only;
  blocking work is offloaded via `asyncio.to_thread` / dedicated executor pools.
- **SQL is parameterized** everywhere in core (the only f-string SQL found belongs
  to vendored package venvs under `backend/data`, not core code).
- **Dependencies are pinned with ranges + a lockfile**; core/package boundary is
  guarded by `scripts/check_core_deps.py`; packages run in private venvs on loopback.
- **AuthZ coverage** is broad: privileged routers (backup, cron, docker mutations,
  systemd, terminal, access-control, ethos_service) carry router-level
  `require_admin`; the public-path set is exact, not prefix-based.
- The backlog (`TODO.md`) shows P0-01…P0-13 and most P1 items already closed —
  this audit did **not** re-litigate those; it looked for what remains.

Measured idle footprint is healthy: **~121 MB RSS, ~2 % CPU, 11 threads** for the
whole NAS control plane (numbers in `PERFORMANCE_FINDINGS.md` §Baseline).

The findings that remain cluster into four themes:

1. **Internet-facing hardening gaps** — no request-time brute-force throttle on
   `/api/auth/login`, no security headers/CSP on the SPA, and third-party CDN
   scripts (Tailwind, CodeMirror) execute with access to the JWT in
   `localStorage`. Individually medium; together they matter if any port is ever
   published through a reverse proxy.
2. **A few authorization gaps for non-admin users** — health-monitor config,
   Docker *read* endpoints, and cross-account file-event broadcast.
3. **Resource-exhaustion vectors** — no server-side upload size cap or free-space
   precheck; a cancelled upload can orphan `.part` files.
4. **Frontend load cost** — a 200 KB / 3 243-line `index.html` plus runtime
   Tailwind JIT and CDN fetches dominate first paint on weak hardware.

None of these is a "drop everything" critical: the system's threat model today is
primarily LAN + trusted accounts, and it defends that well. The roadmap therefore
prioritizes closing the gaps that would become critical the moment the box is
exposed beyond the LAN.

## 2. Current architecture map (verified)

```text
backend/
  main.py            app init, exact-path public set, JWT middleware, SPA serving
  config.py          settings singleton; env-only reads; JWT secret bootstrap
  routers/           40+ modules, ~23.8k LOC (largest: downloads 2873, gallery 2211,
                     music 2155, video_station 1717, editor 1679, files 1415)
  services/          ~70 modules, ~37.7k LOC (json_store, path_scope, package_*,
                     backup_*, camera_*, video_*, download_*)
frontend/
  index.html         SPA shell — 200 KB / 3 243 lines (design system inline; TODO P3-10)
  static/app.js      bootstrap/wiring (31 KB)
  static/core/       33 shared modules (api, ws w/ backoff+jitter, poller, progress,
                     window-manager, notification-center, ui-shell, upload-engine…)
  static/apps/       19 desktop apps; notes/videos/music/books/terminal PWAs
deploy/              ethos-nas.service (system user, memory bounds, start-limit),
                     root helpers: ethos-update, ethos-set-password, ethos-user-accounts…
setup_scripts/       install + consolidated narrow sudoers (old broad ones inert)
tests/               189 script-style test files (~80 pytest-style funcs; the rest use
                     a check() harness run by run_tests.py)
```

Key runtime facts observed on the live host:

- Production runs from this checkout (`/home/<user>/apps/compose/ethos-nas`),
  `ETHOS_DATA_DIR=backend/data` (2.2 GB, contains package venvs — see
  `ARCHITECTURE_RECOMMENDATIONS.md` §A2).
- systemd unit: dedicated `ethos-nas` user, `MemoryMin/High`, `OOMPolicy=stop`,
  `StartLimitBurst=10`, `MALLOC_ARENA_MAX=2`, graceful shutdown 10 s.
  No sandboxing directives yet (tracked as TODO P5-01).
- Lifespan starts ~20 subsystems (broadcasters, schedulers, samplers, camera
  threads, download engine, package autostart, guards) and tears them all down;
  every startup step is individually try/except-wrapped — a failed optional
  subsystem cannot prevent boot.
- WebSocket endpoints (`/ws/files/events`, `/ws/logs`, `/ws/notifications`,
  `/ws/surveillance`, `/ws/terminal/*`, stats) all authenticate via `?token=`
  JWT before accept; terminal and logs additionally require admin.

## 3. Findings index (severity → document)

| ID | Severity | Title | Where |
|----|----------|-------|-------|
| S1 | HIGH (when exposed) | No request-time brute-force throttle on login | `routers/auth.py:128-165` |
| S2 | MEDIUM | PAM auth runs synchronously on the event loop | `routers/auth.py:160` |
| S3 | MEDIUM | Health config/check-now lack admin check | `routers/health.py:53,64,76` |
| S4 | MEDIUM | Docker read endpoints open to any user | `routers/docker.py:341,396,479,587,819` |
| S5 | MEDIUM | File-event WS broadcasts cross-account | `routers/file_events_ws.py:69-93` |
| S6 | MEDIUM | No security headers/CSP; CDN scripts trust | `frontend/index.html:18,33-39` |
| S7 | MEDIUM | No upload size cap / free-space precheck | `routers/files.py:1074+` |
| S8 | LOW-MED | JWT: no revocation; `?token=` in URLs | `main.py:380-397` |
| S9 | LOW | Loose cookie sniffing; qb SID cookie flags | `main.py:387`, `qb_compat.py:342` |
| S10 | LOW | Legacy world-readable `backend/users.json` | repo tree (git-ignored) |
| P1 | HIGH (UX) | CDN + 200 KB index.html dominate first paint | `frontend/index.html` |
| P2 | MEDIUM | no-cache revalidation of ~90 modules per load | `main.py:538-556` |
| ST1 | LOW | Orphan `.part` on cancelled upload | `routers/files.py:1104-1124` |
| STA-1 | MEDIUM | 8 detached `create_task` sites bypass the task registry | §7.1 |
| STA-2 | LOW | Broad silent catches — annotated, guard-green; narrow opportunistically | §7.1 |
| STA-3 | LOW-MED | Gallery index rebuilt without `_INDEX_LOCK` (hypothesis, untested) | §7.1 |
| TG1–TG4 | — | Test-coverage gaps: zero-coverage routers/WS endpoints, missing guards for STA-1/STA-3, scale tests absent | §8 |
| A1-A4 | — | Oversized routers, DATA_DIR in repo, hand-rolled JWT | see architecture doc |

Full evidence, attack scenarios and regression-test proposals: `SECURITY_FINDINGS.md`.

## 4. Positive confirmations (things the audit verified as sound)

- `path_scope.sanitize()` resolves symlinks for the scope check and rejects
  `<DATA_DIR>` for every identity including admins' user-facing endpoints;
  `scope_request` is correctly `async def` (contextvar propagation).
- Share-link tokens: `secrets.token_urlsafe(16)` (~128 bits), expiry + download
  caps enforced in `_resolve_link`; public file serving re-validates ownership
  scope with `sanitize_for` (a shared grant can never widen a public link).
- Photos Private section: PBKDF2-SHA256 600k iterations, AES-256-GCM at rest,
  verification hash persisted instead of the PIN (`services/gallery_private.py`).
- Gallery indexing is **incremental** (size+mtime comparison, EXIF only for
  new/changed files, runs in an executor, per-account SQLite catalog) — the
  "repeatedly re-process unchanged photos" risk does not exist.
- Uploads: streamed 1 MiB chunks, `.part` + `os.replace`, no silent overwrite
  (`unique_dest`), raw-file serving locked down with sandbox CSP + nosniff
  (`routers/files.py:758-770`).
- Frontend WS client: exponential backoff with full jitter, auth-failure stop;
  centralized `poller.js` replaced eleven per-app `setInterval`s.
- systemd: crash-loop guard, memory bounds with documented rationale, correct
  `KillMode=mixed` after the 2026-11-22 incident.

## 5. Technical debt inventory (delta vs TODO.md)

TODO.md already tracks the big splits (P2-01…P2-06), index.html extraction
(P3-10), systemd hardening (P5-01), etc. **New** items not yet in the backlog:

1. Login throttle + off-loop PAM (S1/S2) — no TODO entry.
2. Health/Docker-read/file-events authorization gaps (S3/S4/S5) — no entry.
3. Security headers middleware + vendoring CDN assets (S6/P1) — no entry.
4. Upload quota / free-space precheck (S7) — no entry.
5. JWT revocation / logout invalidation (S8) — no entry.
6. Orphan `.part` cleanup for cancelled uploads (ST1) — retention sweeper covers
   chunk temp dirs but not `.part` next to the destination (hypothesis, untested).

## 6. Verdict

Production-ready for its current LAN-centric deployment **after** the P0/P1 items
in `OPTIMIZATION_ROADMAP.md` land (all small, all additive). The architecture —
core/package separation, scoped filesystem access, atomic state, guarded deps —
is appropriate for a long-lived personal NAS and should be preserved as-is;
the roadmap deliberately avoids structural churn.

## 7. Stability audit (re-audit 2026-12-15 — Phase 8, issue #12)

Method: AST scan of all 160 `backend/**` files (excluding `.venv`, `data/`,
vendored package venvs) plus targeted greps; every hit was then verified by
reading the code path end to end. Findings are marked **verified** (code path
read end to end) or **hypothesis** (static analysis only, untested). No
production code was modified.

### 7.1 New findings

| ID | Severity | Title | Where |
|----|----------|-------|-------|
| STA-1 | MEDIUM | 8 detached `create_task` sites bypass `task_registry.spawn()` | §7.1 below |
| STA-2 | LOW | Broad `except Exception: pass` sites — annotated, guard-green | `routers/docker.py:180`, `routers/gallery.py:423`, `routers/music.py:2139` (+~115 more) |
| STA-3 | LOW-MED (hypothesis) | `gallery_trash` mutates the shared index without `_INDEX_LOCK` | `routers/gallery.py:987,1044-1047` |

**STA-1 — detached background tasks (verified).**
`services/task_registry.py` (P1-06) exists precisely to fix the
fire-and-forget class of bugs — task GC'd mid-flight, exception never logged,
not drained at shutdown — and 24 call sites use it. Eight sites still use a
bare-statement `asyncio.create_task`:

- `routers/downloads.py:885` (`_auto_extract_task`), `:1183` and `:1376`
  (`_pump()` from `call_later` timers), `:1413` (annotated "intentional: a
  failure here must not break the caller");
- `routers/files.py:1443` (gallery-rescan trigger on trash restore — the spawn
  itself is wrapped in try/except with a warning, but the task body is detached);
- `routers/gallery.py:743`, `:875`, `:978` (`_run_rescan` triggers; `:743`
  catches `RuntimeError` for the no-event-loop context, `:978` runs under
  `_INDEX_LOCK`).

Mitigations verified: `_run_rescan` self-logs (`logger.error("Gallery rescan
failed for %s: %s")`) and resets its `scanning` flag in `finally` under the
lock (`gallery.py:699-719`); `_pump_safe` wraps `_pump` with logging
(`downloads.py:1589-1596`). But `_auto_extract_task_scoped` has **no** internal
catch — its exceptions surface only as "Task exception was never retrieved"
warnings, and none of the eight are drained by `task_registry.shutdown()`.
**Fix:** route all 8 through `task_registry.spawn(..., name=...)`; add an AST
guard test that fails on new bare `create_task` statements in routers/services.

**STA-2 — broad silent catches (verified, not a violation).**
The repo logging guard (`scripts/check_logging.py`) passes: every silent handler
is annotated as intentional. Sampled sites are reasonable: port-holder
discovery (`docker.py:180`, "must not break the caller"), EXIF coordinate parse
fallback (`gallery.py:423`), best-effort `upstream.close()` in `finally`
(`music.py:2139`). Noted as hygiene only — narrow the exception type where the
failure mode is known (e.g. the `OSError` family) so a real bug cannot hide
behind an annotation.

**STA-3 — gallery index race (hypothesis, untested).**
`gallery_trash` (`gallery.py:987`) rebuilds `_index_state["items"]` at
`:1044-1047` without holding `_INDEX_LOCK` (the lock is held only at `:706`,
`:718`, `:976`). A concurrent rescan can interleave; worst case is a stale
index entry for a trashed file until the next scan — list reassignment is
atomic in Python, so no corruption, only a lost update. **Verify with a load
test before fixing**; if confirmed, take the lock around the rebuild.

### 7.2 Stability checklist — verified sound

| Area | Evidence |
|---|---|
| Atomicity / partial writes | `json_store.py:123-202`: mkstemp same-dir + fsync + chmod + `os.replace`; corrupt store quarantined to `<name>.corrupt-<ts>.json`. Raw `json.dump` sites in services (`users_store.py:72-98`, `health_monitor_service.py:255-270`, `share_links_service.py:77-90`) are all internal to the same ritual. |
| Idempotency / crash recovery | Download pump replays interrupted tasks at startup (`downloads.py` `start_download_engine` docstring); `_run_rescan` idempotent under its lock (`gallery.py:872` comment + `finally` reset); daily `CONFIG_SNAPSHOT` archives; `startup_guard.check_previous_run()` detects a previously killed run (`main.py:319`). |
| Restart / shutdown ordering | `main.py:161-384`: children stopped first (`shutdown_state.request()` `:333`), then `package_runtime.shutdown_all()` `:338`, then the `task_registry` drain `:365-367`, then `mark_clean()`; the unit runs uvicorn with `--timeout-graceful-shutdown 10`. |
| FD / DB hygiene | Every gallery SQLite site pairs `connect(timeout=15.0)` with `try/finally conn.close()` (`gallery.py:327,374,1049-1056,1135,1168,1199,1307`). Zero bare `except:` in the backend (AST scan, 160 files). |
| WS lifecycle | `/ws/files/events`: JWT verified before accept (close 4001), `WebSocketDisconnect` handled, `_ws_manager.disconnect` in `finally`, cross-thread broadcast bridge via `spawn_on_loop` + `call_soon_threadsafe` with a "loop closed during shutdown" annotation (`file_events_ws.py:75-120`). Frontend client: exponential backoff + full jitter (§4). |
| Blocking-call discipline (docker-py et al.) | 145 `asyncio.to_thread` wrap sites; spot-checked the heuristic's "docker without to_thread" hits — all false positives: services shell out to the docker CLI through subprocess wrappers (`backup_docker.py:128`, `package_cleanup.py:62-85`), not sync docker-py in the loop. |
| Optional-app isolation | Music search degrades per-section failures to empty results + WARNING (`music.py:360-368`); packages run in private venvs/containers behind loopback, guarded by `scripts/check_core_deps.py` — a failing package cannot take the core down. |
| Resource-exhaustion recovery | Disk-full: upload free-space guard (`UPLOAD_MIN_FREE_MB`, `tests/test_upload_guard.py`). Power loss: atomic writes + snapshots (row above). Network loss: WS reconnect lineage (#105/#113). |

### 7.3 Verdict for this phase

The stability surface is sound: the failure classes that matter on a NAS
(partial writes, shutdown ordering, FD leaks, blocking calls in the loop) are
engineered out and guarded. **STA-1** is the only finding worth a code change
now (small, mechanical); **STA-3** needs a load test before anyone touches it;
**STA-2** is hygiene. No new HIGH/CRITICAL stability findings.

## 8. Testing & quality gaps (re-audit 2026-12-15 — Phase 7, issue #16)

Method: full local suite run recorded below; coverage mapped by grepping every
router mount prefix (`main.py:663-713`) and every `/ws/*` path across all 209
test files; each hit verified by reading the test's checks. Read-only phase —
no test code was added or modified here.

### 8.1 Suite baseline (measured, this run)

- Runner: `.venv/bin/python run_tests.py` (custom harness; needs
  `ETHOS_TEST_PASSWORD`; per-test timeout flag available). 209 test files.
- Result of the 2026-12-15 local run (full tree, ~19 min): **207/209 files green,
  5 885 PASS checks, 3 FAIL checks + 1 file-level failure.**
- `tests/test_health_monitor.py` — 3 failed checks sharing one root cause: the
  analysis host exposes **no readable temperature sensors** (empty `temps`
  list → "non-empty temps" fails; 0 sensors ≥40 °C → no warning frames) plus
  one Settings-card render check. Environment-class, not code drift — the same
  class triaged in the #21 QA pass.
- `tests/test_sticky_notes_package_ui.py` — **deterministic** file-level failure
  (re-run confirmed): Playwright `Page.fill: Timeout 30000ms exceeded` on
  `[data-composer]`; the locator resolves to the Quick-add input
  (`<input type="text" data-composer aria-label="Quick add">`) but Playwright
  reports "element is not visible" for the whole window. Candidate root causes:
  the ribbon host hidden at the test's viewport width (contract: ribbon hidden
  below 900 px, `core/package-ribbon.js`) or a collapsed composer state. The
  ribbon guard (`tests/test_package_ribbon.py`) passes, so this is an
  interaction/viewport issue in the package-ribbon area — triage candidate, not
  a core regression.
- Note: the run executed against a working tree that included unrelated
  in-flight edits from a parallel session; those files produced no failures.

### 8.2 Router / WebSocket coverage map (verified)

Every mounted prefix was grepped across `tests/test_*.py`. Covered (≥1
dedicated test file references the prefix): auth, users, setup, files/file_ops,
gallery, moments-except-below see TG1, downloads (+qb compat), music, videos,
backup, shares, sharing, share-links, packages, cron, network, notifications,
health, logs, smart, surveillance (REST), sync (authz-invariant only — see
TG3), system (+os-update/os-image), systemd, terminal, editor, appearance,
disk-clean, processes, access_control (`/api/security`), ethos-nas-service
(authz-invariant only — see TG3), docker (all 15 routes now carry
`require_admin` — S4 fix verified in source; `tests/test_docker_manager_api.py`
asserts engine install/status admin-only).

**Zero-coverage endpoints (TG1):**

| Endpoint | Routes | Existing proximity |
|---|---|---|
| `/api/moments` (`routers/moments.py:94-235`) | library, timeline, highlights, stats, month, item/{path} | none — no test file references the prefix |
| `/api/storage` (`routers/storage.py:129-364`) | disks, partitions, usb mount/unmount/format/relabel/partition/delete-partition/init (mutations admin-gated) | `tests/test_usb_partition.py` is end-to-end at the **service/helper** level; the HTTP router + its `require_admin` gating are untested |
| `/ws/surveillance` (`routers/surveillance_ws.py:39-60`) | JWT-before-accept, close 4001 | `tests/test_surveillance.py` covers REST only |
| `/ws/logs/{container_name}` | container log stream (served by `logs_ws.py`; `docker_logs.py` is a shim kept one release) | error-frame path tested via `/ws/logs?source=container:-bad` (`tests/test_logs_ws.py:147-148`); the path-parameter happy path is not |

### 8.3 Area-by-area gaps with proposed test cases (TG2)

Format: **gap → proposed case → type**. Cross-references to
`SECURITY_FINDINGS.md §Recommended new tests` items 1–7 are marked ✔ where a
recommended test already exists.

1. **Authentication.** Covered: throttle ✔(S1, `test_login_throttle.py`), token
   epoch ✔(S8, `test_token_epoch.py`), setup claim, autoban, users API.
   Gaps: `routers/auth_pam.py` has no dedicated test; token-transport parity is
   not asserted as a trio.
   - `tests/test_auth_pam_modes.py` — mocked PAM driver: locked account → 401 +
     autoban counter increments; expired password → documented behavior;
     PAM unavailable → 5xx-with-detail, never a bare 500. *unit + API*
   - `tests/test_token_transport_parity.py` — same protected request via
     `Authorization` header / cookie / `?token=` → identical status+body;
     expired token → 401 on all three; `?token=` value never appears in
     `<DATA_DIR>/logs/events.jsonl`. *API + security regression*
2. **Authorization.** Covered: S3 health config ✔, S5 WS isolation ✔
   (`test_authz_gaps.py`), non-admin path scope (`test_files_nonadmin_path.py`),
   user isolation, package user access, shares ACL.
   Gap: S4's fix is verified by source inspection, not a live per-endpoint 403
   matrix.
   - Extend `test_authz_gaps.py`: loop `["/containers", "/images", "/volumes",
     "/compose/projects"]` × non-admin token → expect 403 (and admin → 200).
   *API security regression* ✔(S3/S4 item 2, docker half missing)
3. **API validation.** Covered: config validators (`test_config_validation.py`,
   #19), cron schedule parsing, assorted 4xx checks.
   Gap: no systematic per-router validation matrix.
   - `tests/test_api_validation_matrix.py` — for the 10 highest-risk write
     endpoints (files move/copy/delete, shares grant, users create, backup
     create, packages install, downloads add, sync upload, editor save,
     health config): missing field → 4xx; wrong type → 4xx (never 500);
     1 MiB JSON body → rejected gracefully; unknown field → documented
     ignore-or-422. *API*
4. **Filesystem security / path traversal.** Covered: `test_path_scope.py`,
   `test_path_scope_sharing.py`, `test_security_invariants.py`,
   `test_delete_edge_cases.py`.
   Gaps: TOCTOU (sanitize → operate race) and filename-encoding edges.
   - `tests/test_path_toctou.py` — sanitize passes, then the target is swapped
     for a symlink to an out-of-scope path before the write op; the op must
     fail closed or stay in scope. *security regression + failure injection*
   - Extend `test_path_scope.py` fixtures: emoji/RTL/zero-width names,
     >4 096-char paths, trailing dots/spaces. *unit*
5. **DB concurrency.** No dedicated tests anywhere.
   - `tests/test_concurrent_writes.py` — 50 parallel API mutations against one
     json_store: final state consistent, no corrupt file, quarantine empty.
   - `tests/test_gallery_concurrency.py` — the STA-3 load test: rescan + trash
     in parallel loops; index must converge to the filesystem (this also
     settles STA-3 hypothesis → confirmed/refuted). *integration + failure injection*
6. **SQLite transactions.** Gallery tests use SQLite but never exercise
   transaction failure.
   - `tests/test_sqlite_robustness.py` — inject an error mid-transaction
     (monkeypatched conn) → rollback, no partial rows; N readers + 1 writer
     loop → no unhandled "database is locked" past the 15 s timeout. *integration*
7. **WebSocket behavior.** Covered: contract, heartbeat/reconnect (#105/#113
   lineage), logs, notifications, stats, terminal, file-events broadcasts.
   Gaps: TG1 endpoints; close-code matrix not systematic.
   - `tests/test_ws_close_codes.py` — per endpoint (`/ws/files/events`,
     `/ws/logs`, `/ws/logs/system`, `/ws/logs/{container}`, `/ws/notifications`,
     `/ws/stats`, `/ws/surveillance`, `/ws/terminal/{target}`): no token → 4001;
     bad token → 4001; revoked epoch → documented code; reconnect after close
     succeeds. *integration*
8. **Background tasks.** Covered: `test_task_registry.py`, download retry /
   schedule / rebase suite, `test_graceful_shutdown.py`.
   Gaps: no guard against the STA-1 anti-pattern; drain-under-load untested.
   - `tests/test_no_detached_tasks.py` — AST scan of `backend/routers/**` +
     `backend/services/**`: every `asyncio.create_task(...)` must be assigned,
     awaited, gathered, or wrapped in `task_registry.spawn`; a bare expression
     statement fails the test. *unit (static guard)* — regression guard for STA-1
   - Extend `test_task_registry.py`: spawn 5 slow tasks, trigger shutdown →
     all finish or cancel cleanly; no "Task was destroyed but it is pending"
     in captured logs. *integration + failure injection*
9. **Startup/shutdown.** Covered: graceful shutdown, startup guard (crash
   detection), config-snapshot robustness.
   Gap: crash-mid-write consistency (power-loss simulation).
   - `tests/test_crash_consistency.py` — kill the instance mid-save loop →
     restart → store loads old-or-new, never corrupt; quarantine path exercised
     on a deliberately truncated file. *failure injection*
10. **Application isolation.** Strong: 17 package test files +
    `test_core_deps_guard.py` + proxy error/stream tests.
    Gap: corrupted package venv recovery.
    - Extend `test_package_lifecycle.py`: delete/corrupt an installed venv
      mid-life → health check flags it, reinstall path restores. *failure injection*
11. **Error recovery.** Covered: store corruption/quarantine ✔
    (`test_stores.py`: corrupt→default, quarantine kept, damaged bytes intact),
    upload low-space ✔(S7, `test_upload_guard.py`), download fallback/retry
    suite, overview-degraded.
    Gap: disk-full injection beyond the upload path.
    - Extend `test_upload_guard.py` pattern to backup-create and gallery-index
      writes with a fake full-disk fixture → clean error + notification, no
      partial state. *failure injection*
12. **Photo indexing.** Covered: gallery CRUD, rescan (incl. insert variant),
    private section, sharing.
    Gaps: scale + hostile-input robustness; STA-3 (see item 5).
    - `tests/test_gallery_scale.py` — synthesize ~2 000 small images:
      full rescan, delete 10 %, rename 10 %, rescan → index equals filesystem
      exactly; corrupt/EXIF-less files never crash the scan. *integration + performance*
13. **Large datasets.** Nothing real exists.
    - `tests/test_scale_guards.py` — per-store growth caps enforced (bounded
      stores drop/reject past cap, documented); log ring: emit 6 000 events →
      ≤5 files × ≤1 MiB each; downloads queue with 1 000 tasks → API latency
      measured and reported (no hard assert). *performance + integration*

### 8.4 SECURITY_FINDINGS §Recommended new tests — status cross-reference

| # | Recommended test | Status |
|---|---|---|
| 1 | Login throttle 429 (S1) | ✔ `test_login_throttle.py` |
| 2 | Non-admin 403 health config + Docker reads (S3/S4) | ◐ S3 ✔ (`test_authz_gaps.py`); S4 fix in source, live 403 matrix missing → §8.3 item 2 |
| 3 | File-event WS isolation (S5) | ✔ `test_authz_gaps.py` |
| 4 | Security headers + no-CDN CI guard (S6) | ✔ `test_vendor_and_headers.py` (vendoring, CSP, nosniff, referrer, frame-options, 401 headers, sandbox) |
| 5 | Upload low-space refusal (S7) | ✔ `test_upload_guard.py` |
| 6 | Token epoch invalidation (S8) | ✔ `test_token_epoch.py` |
| 7 | Cookie-name auth (S9) | ◐ cookie transport exercised (`test_qb_compat.py`, `test_token_epoch.py`); no dedicated SameSite/Secure flag assertion found |

### 8.5 Priority recommendation

1. **TG1 zero-coverage endpoints** — `/api/moments`, `/api/storage` router+gating,
   `/ws/surveillance`, `/ws/logs/{container}` happy path: live API surface with
   no test at all; cheapest risk reduction per file.
2. **STA-1 static guard** (`test_no_detached_tasks.py`) — turns the §7.1 finding
   into a permanent regression gate; tiny AST test.
3. **Concurrency pair** (`test_concurrent_writes.py` + `test_gallery_concurrency.py`)
   — settles the STA-3 hypothesis and covers the only whole area (DB concurrency)
   with zero tests.
4. **WS close-code matrix** — one parametrized test file covers all 8 endpoints'\n   auth-failure semantics.
5. **Scale guards** (`test_scale_guards.py`) — the "large datasets" area is
   entirely unmeasured today.

Each proposed test becomes a testing requirement of its implementation issue
(#17–#21 pattern); none of them blocks this phase's deliverable.