# SECURITY_FINDINGS — EthOS-NAS audit

Threat model assumed: hostile internet possible via reverse proxy; authenticated
non-admin users are semi-trusted (may probe for escalation); malicious files may
be uploaded; LAN scanners are noise. Every finding cites code evidence gathered
on 2026-12-10 at commit `633f90a`.

---

## S1 — No request-time brute-force protection on `POST /api/auth/login` — HIGH (when exposed)

**Evidence.** `backend/routers/auth.py:128-165` — `login()` calls
`pam_authenticate()` with no per-IP or per-user attempt counter. The only
in-process limiter (`_PASSWORD_FAILURES`, lines 33-36, 227-260) guards
*password change*, not login. Brute-force defence is delegated to
`services/autoban_service.py`, which scans emitted login-failure events on a
background sweep (`SWEEP_SECONDS = 60`, line 48) and writes `ufw deny` rules —
i.e. protection starts up to a full sweep *after* the first attempts and only
exists when UFW is active and the operator enabled autoban (default config is
`dry_run`-capable, lines 267-269).

**Attack scenario.** Attacker reaches :9000 (port-forward, reverse proxy, or
compromised LAN device) and runs an online password guesser against every system
account. PAM validates against the *whole host's* credential store; one weak
account = shell-level foothold, and the terminal router then offers `su - <name>`
targets to any admin.

**Impact.** Credential compromise of the host; full NAS takeover via seeded admin.

**Remediation.** Add an in-process sliding-window limiter on `/api/auth/login`
keyed by client IP (reuse the pattern from `routers/setup.py:160`), e.g. 10
attempts / 10 min / IP with exponential soft-delay, plus a per-username counter
to slow username-targeted spraying. Keep autoban as the second layer.

**Regression test.** Fire 15 bad logins from one fake client IP against a TestClient;
assert the 11th+ returns 429 and that a different IP is unaffected; assert success
resets the counter.

---

## S2 — PAM authentication blocks the event loop — MEDIUM (stability + DoS amplifier)

**Evidence.** `backend/routers/auth.py:160` — `pam_authenticate()` (a synchronous
`pamela.authenticate` call, `routers/auth_pam.py:35-57`) is invoked directly from
`async def login`. PAM stacks (pam_unix hashing, pam_systemd, network-backed
modules) can take tens to hundreds of ms; every other request — including
WebSocket heartbeats and the stats sampler — stalls for that duration.

**Attack scenario.** Combined with S1: a burst of concurrent login requests
serializes on the single event-loop thread, degrading the entire UI for all users
(a cheap application-level DoS), while PAM's own lockout/pam_faillock absorbs
the password side.

**Remediation.** `await asyncio.to_thread(pam_authenticate, ...)` — one-line fix;
also wrap `seed_admin_from_system()` / `users_store` writes on the same path if
they touch slow I/O (verify first).

**Regression test.** Hard to unit-test meaningfully; assert via a monkeypatched
slow `pam_authenticate` that a concurrent `/api/system/status` request is not
delayed beyond its own work.

---

## S3 — Health-monitor config and check-now are not admin-gated — MEDIUM

**Evidence.** `backend/routers/health.py` — the router is created bare
(line 21, `APIRouter()` with no dependencies) and `PUT /api/health/config`
(line 64), `DELETE /api/health/config` (line 76) and `POST /api/health/check-now`
(line 53) have no `require_admin`. Any authenticated user can:

- raise `disk_warn_percent` / `memory_warn_percent` to 100 → **silently disable
  all NAS health alerting** (defensive-evasion primitive for other attacks);
- set `check_interval_seconds` (bounded only by the model) → churn;
- trigger `check-now` repeatedly → each run can emit broadcast notifications.

Compare: every comparable privileged router (backup, cron, systemd, disk-clean,
ethos_service) uses `APIRouter(dependencies=[Depends(require_admin)])`.

**Remediation.** Add `require_admin` to the three mutating endpoints (keep
`GET /status` for all users — it is a read).

**Regression test.** As a non-admin user: PUT config → 403; POST check-now → 403.

---

## S4 — Docker/containers/images/volumes/compose *read* endpoints open to any user — MEDIUM

**Evidence.** `backend/routers/docker.py` — mutations are admin-gated, but
`GET /docker/engine` (341), `GET /containers` (396), `GET /images` (479),
`GET /volumes` (587), `GET /compose/projects` (819) carry no role check. These
expose container names, mount source paths, image inventory and compose project
names — reconnaissance material (e.g. reveals where backups/secrets live on the
host) to the least-privileged account.

**Impact.** Information disclosure aiding escalation or targeted attacks; no
direct write path found (mutations are gated).

**Remediation.** Decide deliberately: either gate reads with `require_admin`
(consistent with "Docker is admin surface") or trim the payload for non-admins
to name+status only. Recommendation: admin-only, matching the mutation policy.

**Regression test.** Non-admin GET `/api/containers` → 403 (or reduced shape).

---

## S5 — `/ws/files/events` broadcasts file mutations to *all* authenticated users — MEDIUM

**Evidence.** `backend/routers/file_events_ws.py:69-93` — the socket authenticates
any valid JWT (no role/ownership filter) and `_ws_manager.broadcast` pushes every
mutation event (`broadcast_file_event`, lines 94-103) to every connection. Event
payloads carry absolute paths and file names (see `files_service.broadcast_mutation`
call sites, e.g. `routers/files.py:1129`).

**Attack scenario.** Non-admin user B keeps the socket open and learns every path
user A copies/moves/deletes/uploads — cross-account metadata disclosure
(photo filenames, home-directory structure).

**Remediation.** Tag events with the acting username (already known at broadcast
time) and filter per connection like `notifications_ws.py` does for named
recipients; or restrict the socket to admins if only File Manager uses it.

**Regression test.** Two users connected; user A mutates a file in A's home;
assert B receives no frame referencing A's path.

---

## S6 — No security headers on the SPA; third-party CDN scripts run with full trust — MEDIUM

**Evidence.**

- `backend/main.py` — no middleware sets `Content-Security-Policy`,
  `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy` or HSTS for the
  main app (only the raw-file download path sets a sandbox CSP,
  `routers/files.py:758-770` — good, but that is not the app).
- `frontend/index.html:18` loads `https://cdn.tailwindcss.com` (a runtime JIT
  compiler) and lines 33-39 load CodeMirror from `cdnjs.cloudflare.com`. xterm is
  already vendored locally (`/static/vendor/xterm/`), proving the pattern exists.

**Attack scenarios.** (a) Any CDN compromise or DNS hijack injects JS that reads
the JWT from `localStorage` (`static/core/api.js:7`) and calls the API as the
victim — including admin terminals. (b) Without CSP, any reflected/stored XSS in
app-rendered content has no second line of defence. (c) Offline/air-gapped LAN:
the UI waits on unreachable CDNs at every load.

**Remediation.** Vendor Tailwind (prebuilt CLI output — also fixes P1 perf) and
CodeMirror under `static/vendor/`; add a headers middleware with a starting CSP
(`default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data: blob:;`
plus what the app genuinely needs), `X-Content-Type-Options: nosniff`,
`Referrer-Policy: same-origin`, and `X-Frame-Options: DENY` (package iframes use
their own origins — verify against `package_schema.py` proxying before enforcing).

**Regression test.** `tests/test_security_headers.py`: GET `/` carries CSP +
nosniff; grep CI guard that no `http(s)://` `<script src>` remains in
`frontend/*.html`.

---

## S7 — No server-side upload size cap and no free-space precheck — MEDIUM

**Evidence.** `backend/routers/files.py:1074-1124` streams the body in 1 MiB
chunks with `.part`+rename atomicity (good), but nothing bounds total size and no
`shutil.disk_usage`/`statvfs` check precedes the write. No uvicorn-level body
limit is configured either.

**Attack scenario.** Any authenticated user (scope: own home + /mnt + /media)
uploads until the volume is full. Disk-full then hits `<DATA_DIR>` (SQLite,
json_store writes), journald and every package — a NAS-wide outage from one
account, and partial-write corruption risk exactly where irreplaceable data lives.

**Remediation.** (1) Precheck free space on the destination filesystem before
streaming and refuse below a configurable floor (e.g. `ETHOS_UPLOAD_MIN_FREE_MB`,
default 512 MiB); (2) optional per-user quota later; (3) re-check periodically
during the chunk loop for very large files.

**Regression test.** Monkeypatch `shutil.disk_usage` to report low space →
upload returns 507 and writes nothing; normal upload still succeeds.

---

## S8 — JWT has no revocation path; tokens travel in query strings — LOW-MEDIUM

**Evidence.** `backend/main.py:380-397` accepts the token from the
`Authorization` header, *any* cookie starting with `eyJ`, or `?token=` (plus a
regex fallback for `ethos_…` API keys). `routers/auth.py:_create_token/_verify_token`
(76-108): HS256, 24 h expiry (`config.py:93`), no `iat`-based invalidation, no
server-side session record — logout is client-side only; a leaked token or API
key stays valid up to 24 h. Query-string tokens land in proxy/access logs,
browser history and (for media URLs) potentially `Referer`.

**Mitigations already present.** Signature verification is constant-time
(`hmac.compare_digest`), expiry checked, `alg` is not attacker-controlled (the
verifier recomputes HMAC-SHA256 unconditionally — no alg-confusion), API keys are
compared with `compare_digest` (`auth_pam.py:168`).

**Remediation.** Cheapest meaningful step: persist a per-user `token_epoch`
(bump on password change / API-key regenerate / admin "log out all sessions")
and embed it in the JWT claim; middleware rejects stale epochs. Keep `?token=`
only for `<img>`/media/WebSocket use (documented), and add
`Referrer-Policy: same-origin` (S6) to blunt the leak.

**Regression test.** Bump epoch → old token gets 401 while a freshly issued one
passes; password change bumps epoch.

---

## S9 — Loose cookie sniffing; qBittorrent SID cookie without SameSite/Secure — LOW

**Evidence.** `main.py:385-388` and `routers/terminal.py:717-724` accept *any*
cookie whose value starts with `eyJ` as a bearer credential. `qb_compat.py:342`
sets the SID cookie with `httponly=True` but deliberately no SameSite (documented
trade-off for Radarr/Sonarr .NET clients) and no `Secure` flag.

**Impact.** A cookie injected by another origin on the same hostname (compromised
sibling subdomain, any local XSS setting `document.cookie`) can ride along as
auth.qb SID CSRF surface is limited because CORS is locked to localhost origins
outside DEBUG (`main.py:329-336`) and browsers won't send the cookie on
cross-site POST under default Lax — but the explicit no-SameSite comment means
some clients set it explicitly.

**Remediation.** Name the auth cookie (e.g. `ethos_token`) and match on the name
instead of the `eyJ` prefix; for SID, keep behavior but document that it is only
safe behind the localhost-CORS policy, or set `SameSite=Lax` and re-test
Radarr/Sonarr.

**Regression test.** Cookie named arbitrarily with `eyJ…` value no longer
authenticates once the rename lands; named cookie does.

---

## S10 — Legacy world-readable `backend/users.json` — LOW

**Evidence.** Live store is `<DATA_DIR>/users.json`, mode `0600` (verified:
`-rw-------`, and `users_store.py:80` chmods new writes to 0600). But the legacy
file `backend/users.json` still exists in the checkout, mode `0644`
(`other::r--`), containing a `password_hash` field (currently empty string) —
a leftover from the pre-P0-04 two-store layout. It is git-ignored (verified via
`git check-ignore`), so no history leak; exposure is local-only.

**Remediation.** Delete the legacy file (the migration in `users_store.py`
already adopted it) or scrub it to `[]` + 0600. Add a startup guard that logs if
any legacy path reappears world-readable.

**Regression test.** Trivial filesystem assertion in an existing store test.

---

## Verified-sound (no finding)

- **Path traversal / symlink hops**: `path_scope.sanitize*` realpath-checks and
  rejects `<DATA_DIR>` for every identity; write vs read vs public-link variants
  are used consistently (`tests/test_path_scope_sharing.py` guards the invariant).
- **SQL injection**: all core SQL parameterized; the f-string SQL found by grep
  lives in `backend/data/packages/**` venvs (package-owned, out of core scope).
- **Command injection**: zero `shell=True`/`os.system` in core; git/ffmpeg/rsync
  invocations are argv lists.
- **Deserialization**: no `pickle`/`yaml.load`/`marshal` in core.
- **WS auth**: every `/ws/*` verifies the JWT before accept; terminal + logs also
  require admin; terminal enforces per-user and global session caps.
- **Share links**: 128-bit tokens, expiry/cap enforcement, owner-scope
  re-validation via `sanitize_for`.
- **Photos Private**: PBKDF2 600k + AES-256-GCM; PIN never persisted.
- **JWT secret bootstrap**: refuses to run with the placeholder unless
  `ETHOS_ALLOW_INSECURE=1` (`main.py:_warn_insecure_config`), auto-generates a
  0600 random secret otherwise (`config.py:_bootstrap_jwt_secret`).
- **Setup claim wizard**: rate-limited (5/10 min/IP) with claim-mode policy.
- **CORS**: `allow_origins` limited to configured list outside DEBUG; credentials
  on. (Note: `allow_credentials=not settings.DEBUG` with wildcard origins in
  DEBUG is dev-only — acceptable.)

## Recommended new tests (summary)

1. Login throttle 429 behavior (S1). 2. Non-admin 403 on health config, Docker
reads (S3/S4). 3. File-event WS isolation between accounts (S5). 4. Security
headers + no-CDN-script CI guard (S6). 5. Upload low-space refusal (S7).
6. Token epoch invalidation (S8). 7. Cookie-name auth (S9).