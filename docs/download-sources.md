# Downloads — source selection & alternative sources

Plan for extending the Download Manager beyond debrid-only routing: explicit per-task
source selection (including plain HTTP), dynamic hoster knowledge, a stronger HTTP
engine, FTP, a local torrent engine and yt-dlp/ffmpeg streaming support.

Epic: **ethos-nas#164**. Spec baseline: `docs/download-station.md`, `docs/download-providers.md`.
Status verified against the code on **2026-12-18**.

## Current state

- Plain HTTP **already works**: `kind: http` runs the built-in engine
  (`services/download_transfer.stream_to_file`): Range/resume, retries with backoff,
  mirrors, global/per-task/per-package limits, pause/resume/cancel, schedule, disk guard,
  `Content-Disposition` (`filename=` only), `.part` + atomic rename, auto-extract.
- Routing in `add_task()` (`routers/downloads.py`) is hardcoded: hosts on `FILE_HOSTERS`
  (`services/download_urls.py`) / `KNOWN_HOSTERS` (`services/download_providers.py`) go to
  the configured link provider (AllDebrid/tb7.pl); every other http(s) URL runs the direct
  engine; magnets/.torrent go to a torrent debrid (Real-Debrid/AllDebrid/TorBox).
- Freezed `FILE_HOSTERS`/`KNOWN_HOSTERS` lists already drift apart.
- Missing: per-task source choice, dynamic hoster list, local torrent
  (no debrid), streaming resolution (yt-dlp/ffmpeg), per-task HTTP headers/cookies.
  (`ftp`/`ftps` landed with #168 — see Phase 4.)

## Data model

`AddTaskRequest` gains an optional `source`:

| value | meaning |
|---|---|
| `auto` (default, also empty) | current behaviour: known hoster → link provider, else direct HTTP; magnet → torrent slot |
| `direct` | always the built-in HTTP engine (also for hosts on the hoster lists); rejected for `magnet:` |
| `<provider_id>` | force that provider: `alldebrid`/`tb7` for hoster links (needs `CAP_LINK_UNLOCK`, complete credentials and host match), `realdebrid`/`alldebrid`/`torbox` for magnets |

Stored on the task as `source` (normalized: `auto` | `direct` | provider id) and returned
by `_public()`. Missing/legacy tasks read back as `auto`.

Pure decision helpers live in `services/download_providers.py` (no router state):
`parse_source(raw)`, `select_link_route(cfg, url, source)`,
`select_torrent_provider(cfg, source)`. They raise `SourceError(ValueError)` with a
user-facing message; the router maps it to HTTP 400.

## Security invariants (unchanged)

- `path_scope.sanitize` for destinations, `safe_join` for engine/provider supplied names.
- `_reject_private_url` / `is_blocked_ip` for every new scheme **and** every redirect hop.
- Per-owner task filtering (`owner`) on every endpoint; admin-only engine config.
- No secrets (credentials, cookies, Authorization headers) in `_public`, logs or
  `downloads_tasks.json`.
- Subprocess argument lists only, blocking calls through `asyncio.to_thread`.
- Heavy dependencies (yt-dlp, ffmpeg, libtorrent/aria2) stay in packages with
  `runtime: "venv"` and are called over loopback via `package_client` (`check_core_deps.py`).

## Phases / tickets

| # | Ticket | Repo | Status |
|---|---|---|---|
| 1 | ethos-nas#165 — `source` per task (`auto`/`direct`/`<provider>`) in API | ethos-nas | [x] |
| 1 | ethos-packages#50 — UI „Download via" + source tag | ethos-packages | [ ] |
| 2 | ethos-nas#166 — dynamic provider hosters + `custom_hosters` + probe (Test link) | ethos-nas | [ ] |
| 3 | ethos-nas#167 — HTTP engine: per-task headers/cookies, redirect SSRF guard, `filename*` | ethos-nas | [x] |
| 4 | ethos-nas#168 — `ftp://` + `ftps://` | ethos-nas | [x] |
| 5 | ethos-nas#169 — local torrent provider slot + ethos-packages#52 engine package | both | [ ] |
| 6 | ethos-nas#170 — yt-dlp/ffmpeg routing + ethos-packages#51 engine package | both | [x] |

### Phase 1 — `source` per task (ethos-nas#165)

- `backend/routers/downloads.py`: `AddTaskRequest.source`, routing through helpers,
  `_public()` exposes `source`.
- `backend/services/download_providers.py`: `parse_source`, `select_link_route`,
  `select_torrent_provider` + `SourceError`.
- `tests/test_download_providers.py` (unit matrix), `tests/test_download_providers_api.py`
  (API: forced provider / direct / invalid).
- Docs: `docs/download-station.md` API table + data model.

Acceptance:

- [x] `POST /tasks` accepts `source`; unknown value → 400; task returns `source`.
- [x] `source=direct` forces the built-in HTTP engine even for `FILE_HOSTERS`/`KNOWN_HOSTERS`.
- [x] `source=<provider>` forces that provider (capability + credentials + host match;
  magnet: torrent capability); contradictions → readable 400; `auto` unchanged.

### Phase 2 — dynamic hosters + probe (ethos-nas#166 → children #175, #176)

- **Probe: DONE** (ethos-nas#176):
  - `POST /api/downloads/tasks/probe` (`routers/downloads.py`) — any logged-in user
    (JWT; no filesystem access → no path scope). `HEAD` with a 10 s timeout through
    `asyncio.to_thread`; servers refusing HEAD (405/501) fall back to a GET with
    `Range: bytes=0-0`. SSRF guard identical to `add_task` (`_reject_private_url`,
    non-admins → 403 on private/loopback/link-local), **re-checked on every redirect
    hop** for non-admins (hop cap 5). Per-user rate limit (10 probes / 60 s sliding
    window, `_PASSWORD_FAILURES` pattern) → 429 + `Retry-After`. Errors map to
    readable statuses: host 404 → 404, host 401/403 → 403 ("premium hosters often
    need a provider account"), host 429 → 429, everything else/network → 502; details
    only ever name the host the caller supplied.
  - Response: `{size, name, content_type, hoster, needs_provider}` — `size` from
    Content-Length (null when absent), `name` from Content-Disposition (`filename=`
    / `filename*=`) with URL-path fallback, `content_type` base MIME. `hoster` /
    `needs_provider` come from `download_providers.is_premium_hoster()` — today the
    union of the frozen `FILE_HOSTERS`/`KNOWN_HOSTERS` lists (the #175 registry is
    not merged yet; the helper is the single switch point). A known hoster answering
    with `text/html` (or nothing) sets `needs_provider: true` — its landing page can
    only be fetched through a provider account.
  - Pure header parser: `download_urls.parse_probe_headers(url, headers)` (no I/O).
  - Tests: `tests/test_download_probe.py` (unit parser/hoster flags/SSRF guard/
    rate limiter + API on an isolated instance with a local fixture server: 200 with
    Content-Length, HEAD→GET fallback, 404, private target → 403, bad scheme → 400,
    missing JWT → 401, rate limit → 429).
- **Registry: pending** (ethos-nas#175): `backend/services/download_hosters.py` —
  provider hoster lists (AllDebrid `/hosts`, tb7 list) cached in `json_store` with TTL
  + `custom_hosters` from config; routing then uses the cached list instead of the
  frozen `FILE_HOSTERS`. The probe's `is_premium_hoster()` helper switches over
  without endpoint changes.

### Phase 3 — HTTP engine hardening (ethos-nas#167)

- **DONE** (ethos-nas#167):
  - Per-task `headers` on `POST /tasks`: allowlist `Referer`, `Cookie`,
    `Authorization`, `User-Agent` (`download_urls.sanitize_task_headers` —
    canonical casing, no CR/LF, size/count caps). Stored as `_task_headers`,
    listed in `download_tasks._SECRET_FIELDS` → **memory only**, never in
    `downloads_tasks.json`, `_public` or logs. Forwarded to `stream_to_file`
    by the HTTP worker, so internal retries and mirror failover keep them.
    Not applied to FTP (anonymous) or debrid/provider routes (provider headers win).
  - Redirect SSRF guard: `download_transfer._GuardedRedirectHandler` re-resolves
    every hop and refuses private/loopback/link-local targets
    (`is_blocked_ip`) with a non-retryable `RedirectBlockedError`; chain cap
    `MAX_REDIRECTS = 10` for everyone. The exemption is the task creator's admin
    flag snapshotted at creation time (`_allow_private`) — workers run in system
    scope, so the role cannot be re-derived there; background creators fail closed.
  - RFC 5987 `filename*=` decoding: `download_urls.parse_content_disposition`
    (RFC 6266 + 5987, charset-aware percent-decoding, basename sanitisation) is
    used by both the transfer engine's `_on_open` rename and `parse_probe_headers`.
  - Tests: `tests/test_download_transfer.py` (hop guard incl. a real 302→127.0.0.1
    fixture, header pass-through), `tests/test_download_urls.py` (CD parser +
    header allowlist), `tests/test_download_providers_api.py` (API: allowlist 400,
    redirect chain + `filename*` end-to-end, store redaction).

### Phase 4 — FTP (ethos-nas#168)

- `ftp://`/`ftps://` in `ALLOWED_SCHEMES`, `ftplib`-based transfer with resume/size/
  limits/pause; same private-IP guard (including PASV target).
- **DONE** (ethos-nas#168):
  - `backend/services/download_ftp.py` — `stream_from_ftp()` twin of
    `download_transfer.stream_to_file` (same callbacks/`.part` contract): SIZE for
    the total, REST resume with a clean-restart fallback when the server refuses
    REST, bounded retries with backoff, per-task + global token-bucket limits,
    pause/cancel via the stop event (the `.part` survives for a later resume).
    `parse_ftp_url()` splits scheme/host/port/path; `ftps` defaults to implicit
    TLS on 990 (`ImplicitFTPS` wraps before the first read), an explicit port uses
    AUTH TLS (`FTP_TLS.login(secure=True)`) + `PROT P`.
  - `backend/services/download_urls.py` — `ALLOWED_SCHEMES = {http, https, ftp, ftps}`;
    ftp URLs with embedded credentials are rejected (anonymous only, so no secret
    can reach the task store or `_public`).
  - `backend/routers/downloads.py` — `add_task` routes ftp/ftps straight to the
    built-in engine (providers and the streaming engine cannot fetch FTP: any
    other `source` → readable 400); the worker dispatches by URL scheme.
  - Security: `_reject_private_url` covers the scheme like HTTP (hostname→IP before
    connect, non-admins blocked); the PASV/EPSV bounce is impossible because every
    client pins `trust_server_pasv_ipv4_address = False` — the data channel always
    goes to the control-connection peer (the guarded IP), never to a server-
    advertised address. Proven by `tests/test_download_ftp.py` (fixture advertises
    `10.9.8.7` in PASV; the download still comes from the control peer).
  - Tests: `tests/test_download_ftp.py` (local fixture FTP server: full download,
    SIZE, REST resume + refused-REST restart, cancel/resume, unknown SIZE, bounce
    guard, URL parsing), `tests/test_downloads.py` (API e2e through the pump,
    403/400 guards), `tests/test_download_urls.py` (scheme matrix).

### Phase 5 — local torrent without debrid (ethos-nas#169 + ethos-packages#52)

- `ProviderSpec(id="local", kind="engine", capabilities={CAP_TORRENTS})`, selected via
  `debrid.provider="local"`; router talks to the torrent engine package over loopback.

### Phase 6 — streaming engine (ethos-nas#170 + ethos-packages#51)

- `source=engine:<id>` + auto-detection (`.m3u8`/`.mpd`, known streaming hosts) → resolve
  via the download engine package, then a normal `http` task (or delegated download with
  progress sync).
- **Core side: DONE** (ethos-nas#170):
  - `backend/services/download_engine_client.py` — loopback client (`resolve`,
    `start_download`, `status`, `cancel`, `health`) with `EngineMissing`
    (package not installed/running → HTTP **503** + install hint, the
    `ytdlp_service.ENGINE_MISSING` pattern) and `EngineError` (engine failure →
    HTTP **502**) mapping over `package_client`.
  - `backend/services/download_providers.py` — `parse_source` accepts
    `engine:<id>` (`STREAM_ENGINES` registry; unknown id → readable 400),
    `is_streaming_url()` (`.m3u8`/`.mpd` path suffix + `STREAMING_HOSTS` list)
    and the pure `select_engine_route()` decision.
  - `backend/routers/downloads.py` — `add_task` routes streaming URLs to the
    engine: resolve at creation time; `direct: true` → a normal `http` task with
    the resolved URL (re-validated: scheme + private-address guard), otherwise a
    delegated `kind: "engine"` task (`POST /download`, then a worker polls
    `/status` every 2 s and mirrors bytes/speed/eta into the task; finished →
    the engine's `path`/`filename` become the task's; cancel/pause → best-effort
    `POST /cancel`). The pump errors a waiting engine task when the package
    disappears.
  - Decisions: an explicit `engine:` source without the installed package is a
    hard **503**; `auto` detection without the package falls back to the legacy
    direct/hoster routing (no regression for installs without the engine). A
    pinned provider (`source=<provider>`) never uses the engine.
  - Tests: `tests/test_download_engine_routing.py` (stub loopback engine —
    resolve/download/status/cancel, error + timeout mapping, worker progress
    sync, router routing incl. 503/502 paths).
- **Package side: DONE** — `ethos-packages/ethos-download-engine` v1.0.0 (ethos-packages#51):
  `runtime: venv`, yt-dlp 2026.10.26 from a pinned offline wheelhouse, loopback port **8103**,
  optional host ffmpeg for stream merges (`/health` reports availability). Full contract in
  the package README; summary for the #170 router:

  | Endpoint | Request → Response |
  |---|---|
  | `GET /health` | → `{ok, version, yt_dlp, ffmpeg, active}` |
  | `POST /resolve` | `{url}` → `{id, title, extractor, duration, is_live, direct, url, ext, filename, filesize, formats[≤30]}` — `direct: true` + `url` means the core can create a plain `http` task; otherwise delegate |
  | `POST /download` | `{url, dir, stem?}` → **202** `{id, status}` (async) |
  | `GET /status?id=` | → `{status: queued\|downloading\|finished\|error\|cancelled, downloaded_bytes, total_bytes, speed, eta, path, filename, size, error}` — `finished` implies a validated `path` |
  | `GET /downloads` | → `{downloads: [snapshots newest first]}` (bounded in-memory registry) |
  | `POST /cancel` | `{id}` → snapshot; best effort, ends as `cancelled` |

  Path policy: `dir` must be an existing absolute directory (the core validates the scope —
  `download_dir`/`path_scope` — before calling); the engine refuses any final file escaping
  `dir` (realpath containment). URL validation and private-address/SSRF guards stay in the
  core (the engine is loopback-only, core is the only caller). Errors: 400/404 for client
  mistakes, 500 + `{error}` for engine failures; cancel is best-effort via the progress hook.

## File map (features accumulated)

| What | Where |
|---|---|
| Source parsing/decision | `backend/services/download_providers.py` |
| Router routing + `source` field | `backend/routers/downloads.py` |
| HTTP transfer hardening | `backend/services/download_transfer.py`, `backend/services/download_urls.py` |
| FTP/FTPS transfer (#168) | `backend/services/download_ftp.py` |
| Hoster registry (#175, pending) | `backend/services/download_hosters.py` (new) |
| Link probe (#176) | `backend/routers/downloads.py` (`/tasks/probe`), `backend/services/download_urls.py` (`parse_probe_headers`), `backend/services/download_providers.py` (`is_premium_hoster`) |
| Tests | `tests/test_download_providers.py`, `tests/test_download_providers_api.py`, `tests/test_download_transfer.py`, `tests/test_download_ftp.py`, `tests/test_download_urls.py`, `tests/test_download_probe.py` |
| Specs | `docs/download-station.md`, `docs/download-providers.md`, this file |
| Package UI | `ethos-packages/download-manager/frontend/app.js` |
| Engine packages | `ethos-packages/ethos-download-engine/`, `ethos-packages/ethos-torrent-engine/` |
