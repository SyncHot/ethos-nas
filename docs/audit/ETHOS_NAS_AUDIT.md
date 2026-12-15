# EthOS-NAS — Deep System Audit (v2.56.0, commit 633f90a)

Date: 2026-12-10 · Auditor mode: read-only inspection + live baseline measurement.
Stability re-audit (§7): 2026-12-15, v2.56.40 — Phase 8 / issue #12.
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

- Production runs from this checkout (`/home/marcin/apps/compose/ethos-nas`),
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