# OPTIMIZATION_ROADMAP — EthOS-NAS audit

Status: **proposal only — nothing implemented.** Awaiting approval.
Ordering follows the brief: security → data-loss risk → stability → performance →
resources → architecture → minor. Each item is small and independently
revertible; none requires a schema change. Items already tracked in `TODO.md`
are referenced, not duplicated.

Priority key: P0 = do before any internet exposure · P1 = next release cycle ·
P2 = when touched anyway · P3 = backlog/monitor.

---

## P0-1 · Request-time login throttle — Security (S1)

| Field | Value |
|---|---|
| Problem | `POST /api/auth/login` has no per-IP/per-user attempt limit; only the 60 s autoban sweep reacts, and only when UFW is enabled |
| Evidence | `backend/routers/auth.py:128-165`; pattern to copy: `backend/routers/setup.py:47-52,160` |
| Change | Sliding-window limiter in `login()`: 10 fails / 10 min / IP → 429; separate per-username counter (5/10 min) against spraying; success clears the IP bucket |
| Benefit | Removes online password-guessing as the cheapest attack when :9000 is proxied |
| Risk | Legitimate users behind one NAT IP could hit the cap — keep the window short and the message actionable |
| Complexity | S (~40 LOC + test) |
| Verification | New `tests/test_login_throttle.py`: 11th bad login → 429; other IP unaffected; success resets |

## P0-2 · Off-load PAM from the event loop — Security/Stability (S2)

| Field | Value |
|---|---|
| Problem | Synchronous `pamela.authenticate` inside `async def login` blocks the whole server per attempt |
| Evidence | `backend/routers/auth.py:160`; impl `backend/routers/auth_pam.py:35-57` |
| Change | `await asyncio.to_thread(pam_authenticate, …)`; audit the adjacent `seed_admin_from_system()`/store writes on the same path for slow I/O |
| Benefit | Login storms and slow PAM stacks no longer stall WS heartbeats, streams and the UI |
| Risk | Minimal — same call, different thread; PAM is thread-safe here (pamela already used from threads elsewhere) |
| Complexity | S |
| Verification | Manual: time a login while hammering `/api/system/status`; loop stays responsive |

## P0-3 · Close the non-admin authz gaps — Security (S3/S4/S5)

| Field | Value |
|---|---|
| Problem | (a) `PUT/DELETE /api/health/config`, `POST /api/health/check-now` open to any user — alerts can be silently disabled; (b) Docker read endpoints leak host recon data; (c) `/ws/files/events` broadcasts every mutation to every account |
| Evidence | `backend/routers/health.py:21,53,64,76`; `backend/routers/docker.py:341,396,479,587,819`; `backend/routers/file_events_ws.py:69-103` |
| Change | (a) `require_admin` on the three health mutators; (b) `require_admin` on Docker reads (matches mutation policy); (c) tag mutation events with the acting username and filter per connection (mirror `notifications_ws.py`) |
| Benefit | Least-privilege account can no longer blind monitoring, recon the host, or watch other users' file activity |
| Risk | (b) may surprise a "viewer" role that expects container lists — check UI role gating first; (c) File Manager must keep receiving its own events (filter by actor + shares) |
| Complexity | S-M |
| Verification | Extend `tests/test_app_ui.py`-style authz tests: non-admin → 403 on health/docker mutators+reads; two-user WS isolation test for file events |

## P0-4 · Upload guard: free-space precheck (+ size cap option) — Stability/Data-loss (S7)

| Field | Value |
|---|---|
| Problem | Unbounded uploads can fill the volume; disk-full corrupts json_store/SQLite writes NAS-wide |
| Evidence | `backend/routers/files.py:1074-1124` — streaming + atomic rename exist, no `disk_usage` check anywhere in the write path (grep-verified) |
| Change | Before streaming: `shutil.disk_usage(dest_fs)`; refuse < `ETHOS_UPLOAD_MIN_FREE_MB` (default 512) with 507; re-check every 64 MiB during long uploads |
| Benefit | One account can no longer take down the NAS or risk partial writes next to irreplaceable data |
| Risk | Legitimate near-full-volume uploads blocked — floor is configurable and the error names it |
| Complexity | S |
| Verification | `tests/test_upload_guard.py`: mocked low space → 507, nothing written; normal upload passes |

## P1-1 · Vendor frontend assets + security headers — Security/Performance (S6/P1-F1)

| Field | Value |
|---|---|
| Problem | Tailwind Play CDN (runtime JIT) + cdnjs CodeMirror: external trust, offline breakage, slow first paint; app has no CSP/nosniff/referrer policy |
| Evidence | `frontend/index.html:18,33-39`; xterm already vendored (`static/vendor/xterm/`); no header middleware in `backend/main.py` |
| Change | (a) Prebuilt Tailwind CLI CSS committed to `static/vendor/`, drop the CDN script; (b) vendor CodeMirror core+used addons like xterm; (c) add a headers middleware: CSP (`default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data: blob:`), `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `X-Frame-Options: DENY` (verify package iframe proxying first) |
| Benefit | Removes 2 external origins and the in-browser JIT step; XSS/clickjacking second line of defence; UI works offline on LAN |
| Risk | Tailwind prebuild must cover dynamically-injected classes (scan `static/**/*.js`); CSP may need `style-src 'unsafe-inline'` initially because of inline styles — tighten later |
| Complexity | M |
| Verification | Browser LCP before/after on :9002; CI grep guard: no remote `<script src>` in `frontend/*.html`; header assertions in a new test |

## P1-2 · JWT token epoch (revocation without sessions) — Security (S8)

| Field | Value |
|---|---|
| Problem | Stolen token/API key valid up to 24 h; no logout-everywhere |
| Evidence | `backend/routers/auth.py:76-108`; middleware `main.py:459-497` |
| Change | Per-user `token_epoch` in users.json (bump on password change, API-key regenerate, admin "revoke sessions"); embed in JWT; middleware compares |
| Benefit | Real revocation path; pairs with S9 cookie rename |
| Risk | None if epoch defaults to 0 and missing claim = epoch 0 (backward compatible) |
| Complexity | S-M |
| Verification | `tests/test_jwt_epoch.py`: bump → old token 401, new token OK |

## P1-3 · Cookie hygiene — Security (S9)

| Field | Value |
|---|---|
| Problem | Any cookie starting with `eyJ` is accepted as auth (`main.py:385-388`, `terminal.py:717-724`) |
| Change | Set the JWT in a named `ethos_token` cookie at login; match by name; keep Bearer + `?token=` for media/WS |
| Complexity | S · Verification: rename test + existing PWA/media flows still authenticate |

## P1-4 · Move DATA_DIR out of the code checkout — Architecture/Ops (A2)

| Field | Value |
|---|---|
| Problem | Production state (2.2 GB incl. package venvs) lives in `backend/data` inside the git checkout |
| Change | Deployment: set `ETHOS_DATA_DIR=/var/lib/ethos-nas/data` in `/etc/ethos-nas/ethos.env`; migrate once with rsync + checksum; keep repo default for dev. Also delete/scrub legacy world-readable `backend/users.json` (S10) |
| Risk | Migration must be done stopped or with the service quiesced; `users_store` already resolves paths per call |
| Complexity | M (ops, not code) · Verification: checksum tree before/after; health 401 check; one login round-trip |

## P2-1 · Frontend cache strategy rework — Performance (P2-F5)

Only after P1-1 lands and LCP is measured: versioned asset URLs or ETag-only
revalidation for `static/**` while keeping `no-store` for HTML + `app.js`.
Measure first; do not change blind. Complexity M.

## P2-2 · Orphan `.part` cleanup — Stability (ST1)

Cancelled uploads raise `CancelledError` (BaseException) which the current
`except OSError` doesn't catch → orphan `.part` files next to destinations.
Add `except asyncio.CancelledError: cleanup; raise` and let the retention
sweeper reap stale `*.part` older than 24 h. Complexity S.

## P2-3 · Config validation pass — Maintainability (A6)

Post-init validator in `config.py`: clamp/log ranges for intervals and
percentages instead of import-time crashes on typos. Complexity S.

## P3 items (backlog / monitor)

- Gallery SQL filtering if libraries exceed ~10⁶ items (P3-F2, untested hypothesis).
- Concurrent package autostart past ~8 packages (P2-F3).
- Per-package-service memory caps when TODO P5-01 (unit hardening) is done (A1).
- Frontend module size-budget CI check (A5).
- Isolated-instance benchmarks from PERFORMANCE_FINDINGS §7 to replace the
  remaining estimates with numbers.

---

## Suggested execution order

1. **P0-1 → P0-2 → P0-3 → P0-4** (one commit each, tests with each; all additive)
2. **P1-1** (largest; do alone, then measure)
3. **P1-2 + P1-3** together (auth-token cluster)
4. **P1-4** as a scheduled maintenance window
5. P2/P3 opportunistically via the existing TODO.md workflow

Every step: regression test first where feasible, `run_tests.py` green, push to
both remotes, version bump + CHANGELOG per `release-tag-changelog`.