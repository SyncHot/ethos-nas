# PERFORMANCE_FINDINGS — EthOS-NAS audit

Split into: measured baseline (live host), backend analysis, SQLite analysis,
frontend analysis, and photo/media pipeline analysis. Static-analysis claims are
marked as such; nothing here is invented.

---

## 1. Baseline measurements (measured 2026-12-10, live production process)

| Metric | Value | Method |
|---|---|---|
| Service state | active since 17:21:29, PID 218686 | `systemctl show` |
| RSS (main process) | ~121 MB (`VmRSS 123608 kB`) | `/proc/PID/status` |
| cgroup memory | ~214 MB (includes spawned package children in same cgroup) | `MemoryCurrent` |
| Threads | 11 | `/proc/PID/task` count |
| Idle CPU | ~2.0 % over a 5 s window; 4.8 % lifetime average incl. startup | `/proc/PID/stat` deltas, `ps` |
| Health endpoint latency | 1.7 ms (401 unauthenticated round trip) | `curl -w %{time_total}` |
| Startup duration | ~15-20 s to "Application startup complete" incl. 6 package services started serially (~1.1 s each, 17:21:33→17:21:38 in journal) | `journalctl -o short-precise` |
| Journal noise | recurring `pam_systemd … /run/user/1000/bus` warnings from terminal `su` sessions; no error-level app entries in 24 h | `journalctl -p warning` |

Interpretation: the control plane is lightweight. 121 MB RSS and 2 % idle CPU are
appropriate for FastAPI + ~20 subsystems + 6 supervised package services. The
serial package autostart (~1.1 s/package) adds ~7 s to boot; acceptable, but see
P5 below.

Not measured (flagged honestly): API response-time percentiles under load, photo
indexing throughput on a large library, frontend LCP in a browser, SQLite query
plans on the production gallery DB. These need an isolated instance
(`ETHOS_PORT=9002`) and are listed as follow-ups in the roadmap, not guessed here.

---

## 2. Backend / Python

### Verified-good patterns (no action)

- Blocking work is off the loop: `asyncio.to_thread` used ~200+ times across
  routers/services; docker-py always via thread; downloads use a dedicated
  executor pool (`_worker_pool`) so Debrid polling `time.sleep` loops never touch
  the loop (`routers/downloads.py:748-750, 1367`).
- `processes.py:_collect` documents its blocking nature and is always called via
  `to_thread` (line 177, 230).
- No `requests` (blocking HTTP) anywhere in core; `httpx` used for outbound.
- Gallery EXIF/ffprobe work only for new/changed files (§5).

### P2-F1 — Synchronous PAM call on the event loop — MEDIUM

`routers/auth.py:160` calls `pam_authenticate()` inline in `async def login`.
Every login blocks the whole server for the duration of the PAM stack. This is
both a latency bug and a DoS amplifier (see SECURITY_FINDINGS S1/S2). One-line
fix: `await asyncio.to_thread(...)`.

### P2-F2 — Per-chunk thread hop on upload — LOW (micro, note only)

`routers/files.py:1112-1114` does one `asyncio.to_thread(_append_bytes)` per
1 MiB chunk. For a 10 GB upload that is ~10 000 thread-pool dispatches. A
larger buffer (8-16 MiB) or a writer thread with a queue would cut overhead.
Deliberately deprioritized: correctness is good, impact modest.

### P2-F3 — Startup serialization — LOW

Package autostart is serial (~1.1 s each). With more packages installed this
grows linearly. `package_runtime.autostart_all()` could start independent
services concurrently with a bounded semaphore. Only worth doing past ~8 packages.

### P2-F4 — Stats sampler cadence — INFO

`STATS_INTERVAL = 2.0` (config.py) pushes system stats over WS every 2 s to every
connected client. Measured cost is negligible at current scale (2 % idle CPU);
no change recommended, but if client count grows, switch to dirty-flag batching.

---

## 3. SQLite / database

### Verified-good

- Core state is JSON via `json_store` (atomic, versioned, bounded) — not SQLite.
- The only core SQLite use is the gallery media index
  (`routers/gallery.py:323-359`) plus read-only backup inspection
  (`services/config_archive.py`). All queries parameterized. Schema migrations
  are additive `ALTER TABLE … ADD COLUMN` guarded by `PRAGMA table_info`.
- Index load is per-account and cached in memory; queries at request time hit
  the in-memory list, not the DB — no N+1, no per-request query storms found.

### P3-F1 — No WAL mode on the gallery index — LOW

`sqlite3.connect(target, timeout=15.0)` with default journal mode
(`gallery.py:327`). The index is effectively single-writer (scan in executor,
reads from memory), so lock contention is minimal; WAL would only help if
concurrent readers appeared. **Do not enable blindly** — WAL changes durability
semantics (data can be lost on power failure without `synchronous=FULL`); for a
rebuildable index the current default-rollback-journal + 15 s timeout is an
acceptable, arguably safer choice. Recommendation: leave as-is; document.

### P3-F2 — Whole-table loads into memory per account — LOW (scale-dependent)

`_do_scan_scoped` re-materializes the entire catalog into a Python list after
each scan (`gallery.py:664-697`), and moments/gallery filters iterate it linearly.
Fine for 10⁴-10⁵ items (~tens of MB); at 10⁶ photos this becomes the first wall.
If libraries grow that large, move filtering to SQL (the schema already has the
columns and a PK on path). Marked as hypothesis — not measured at that scale.

---

## 4. Frontend

### P1-F1 — CDN dependencies + 200 KB index.html dominate first paint — HIGH (UX)

Evidence: `frontend/index.html` is 200 009 bytes / 3 243 lines with the design
system inline (already tracked as TODO P3-10/Q-08); line 18 loads
`https://cdn.tailwindcss.com` — the Play CDN, a **runtime JIT compiler** that
must download ~300 KB+ and compile classes in-browser on every cold load; lines
33-39 load CodeMirror (css+js+6 addons) from cdnjs. xterm is already vendored
locally, so the fix pattern exists in-repo.

Impact: first paint waits on external network; on a LAN-only or flaky-internet
NAS the UI can hang for seconds (or fail); every reload re-JITs Tailwind. This
is also security finding S6.

Fix: prebuilt Tailwind CLI output committed under `static/vendor/` (content-scanned
against existing classes), CodeMirror vendored like xterm, then extract the
inline design system per P3-10. Expected benefit: removes 2 external origins and
the JIT step; measurable via browser LCP before/after on the isolated instance.

### P2-F5 — no-cache revalidation of every module — MEDIUM

`main.py:538-556` forces `Cache-Control: no-cache` on all JS/CSS/HTML/images.
Correct for correctness (the comment explains the stale-terminal bug it fixed),
but it means every page load revalidates ~90 ES modules + vendor files with 304
round trips. On weak hardware/hi-latency links this adds visible load time.

Fix that keeps the correctness property: content-hash or mtime-based versioned
URLs (`app.js?v=<git describe>` or ETag-only with `no-cache` limited to HTML and
`app.js`). The middleware already relies on ETag 304s, so the cheap path is:
HTML + `app.js` → `no-store` (already), everything else → keep ETag but allow
`max-age=0, must-revalidate` (same as now) **or** move to immutable hashed
assets. Lowest-risk variant: leave as-is until P1-F1 lands, then measure.

### Verified-good

- Central `core/poller.js` replaced 11 per-app intervals; WS client has
  exponential backoff with full jitter and stops on auth failure (`core/ws.js`).
- Only one 1 s interval remains in the shell (clock, `app.js:518`) — trivial.
- Upload engine streams; progress is centralized (`core/progress.js`).
- `localStorage` holds the JWT (see S6/S8 for the trust discussion) and
  desktop-layout caching only.

---

## 5. Photo / media pipeline

Verified against the specific concerns raised in the audit brief:

- **No repeated EXIF extraction**: `_scan_root` (`gallery.py:538-634`) compares
  (size, mtime) against the SQLite row and skips unchanged files entirely;
  `_extract_exif_meta` runs only for new/changed images.
- **Incremental upserts** with `ON CONFLICT DO UPDATE`; orphan cleanup via
  per-root `LIKE` prefix queries + set difference; single `commit()` per scan.
- **Scan off the loop**: `run_in_executor(None, _do_scan, …)` with a per-library
  `asyncio.Lock` and a 30 s auto-rescan floor (`AUTO_RESCAN_MIN_INTERVAL`).
- **Thumbnails**: bounded caches (`THUMB_CACHE_MAX_FILES=20000`,
  `VIDEO_THUMB_CACHE_MAX_FILES=5000`), video thumb concurrency capped at 2,
  child processes get memory limits (`CHILD_*_MEM_LIMIT_MB`) and nice 10.
- **Videos**: ffprobe duration probed once at index time, cached in the row.

No finding beyond P3-F2 (scale hypothesis). This subsystem is well engineered.

---

## 6. Operating system / idle footprint

- Unit already sets `MALLOC_ARENA_MAX=2`, `MemoryMin/High`, `OOMPolicy=stop`,
  `StartLimitBurst`, `LimitNOFILE=65535` — the expensive mistakes are avoided.
- 11 threads at idle is lean (the unit comment about "40+ threads" reflects
  busier periods; current measurement is 11).
- Journal: recurring `pam_systemd` warnings come from terminal `su -` sessions
  (cosmetic noise, not app errors). Consider `StandardDirectory`/session tweaks
  only if journal volume ever matters.
- systemd hardening (NoNewPrivileges etc.) is tracked as TODO P5-01; note the
  sudo-suited helpers mean `NoNewPrivileges=true` would break terminal `su`
  targets — hardening must be scoped carefully when that item is done.

---

## 7. Follow-up measurements (measured 2026-12-21, isolated instance)

All numbers below were measured **2026-12-21 ~14:04 +0100** on qwen4
(192.168.50.119) against an isolated dev instance — `ETHOS_PORT=9002`,
`ETHOS_DATA_DIR=/tmp/ethos-bench-data`, `ETHOS_DEBUG=true`; production :9000
was untouched. Reproduce with (from the repo root):

```bash
source ~/.config/ethos/test-password.env   # optional; falls back to a dev JWT
.venv/bin/python scripts/bench_isolated.py --photos 50000 --requests 300 --concurrency 8 --lcp
```

The script boots/reuses the isolated instance, seeds a synthetic photo tree,
runs every measurement below and writes the raw JSON to
`/tmp/ethos-bench-results.json`. (`wrk`/`hey` are not installed on this host;
the percentiles come from the script's async-httpx bench — 300 requests per
endpoint, concurrency 8, warm-up excluded.)

### 7.1 API latency percentiles (was item 1)

| Endpoint | p50 | p95 | p99 | mean | max | QPS |
|---|---|---|---|---|---|---|
| `GET /api/system/status` | 76.0 ms | 90.5 ms | 95.7 ms | 69.9 ms | 97.3 ms | 114 |
| `GET /api/files?path=/home/marcin&limit=60` | 11.8 ms | 15.9 ms | 17.8 ms | 11.8 ms | 18.6 ms | 663 |
| `GET /api/gallery/items?limit=60&sort=date_desc` (50 k-item library) | 386.7 ms | 452.7 ms | 464.0 ms | 350.6 ms | 465.2 ms | 23 |

Notes:

- The original item cited `/api/files/list` — no such route exists; the
directory listing is `GET /api/files` (router root, `path`/`offset`/`limit`).
- `/api/gallery/items` re-filters and re-sorts the **whole** in-memory index
  per request (`_scoped_items` + `_sort_items`, `routers/gallery_data.py`);
pagination happens after the full sort, so cost grows with library size.
  A second run on the same tree measured p50 259 ms — the 259–387 ms band is
  host-load variance, not a code change.
- `/api/system/status` p50 ~76 ms under concurrency reflects its disk/service
  probing work; unauthenticated single-shot latency on production was 1.7 ms
  (§1).

### 7.2 Frontend LCP / INP (was item 2) — baseline *before* P1-F1

Headless Chromium via Playwright (`--lcp`), viewport 1366×768, isolated
instance, CDN origins reachable:

| Metric | Value |
|---|---|
| Login page LCP | 580 ms |
| Desktop shell LCP (after token injection + reload) | 196 ms |
| Approximate INP after one scripted click (Event Timing) | ~4 ms |

P1-F1 (vendor Tailwind/CodeMirror, §4) is **not implemented yet** — the login
LCP still includes the Tailwind Play CDN JIT and cdnjs CodeMirror. These
numbers are the documented *before* baseline; the *after* half of the original
item stays open until P1-F1 lands and the same command is re-run.

### 7.3 Gallery cold-scan throughput (was item 3)

50 000 synthetic 64×64 JPEGs (~0.7 kB each, no EXIF payload) in 101
directories, cold index on the isolated instance:

- **Scan completed in ≤ 2.03 s → ≥ 24 700 files/s** (0.25 s poll granularity;
  includes `os.walk` + per-file `stat` + EXIF extraction + SQLite upsert).

Caveat, flagged honestly: tiny EXIF-less JPEGs are the fast path of
`_extract_exif_meta`; real multi-MB camera JPEGs with EXIF/GPS will scan
slower, and a real library additionally pays thumbnail/sharpness passes that
this measurement does not cover. Treat this as an upper-bound throughput for
the indexing pass, not a prediction for a 50 k real-photo library.

### 7.4 EXPLAIN QUERY PLAN (was item 4)

The production `gallery_index.db` lives under `/opt/ethos-nas/backend/data`
(`drwx------ ethos-nas`) and is not readable without owner-level access, so
the plans below were measured on the isolated instance's DB — created by the
same `services/gallery_index.py` schema code, therefore schema-identical.
Flagged honestly per the acceptance criteria rather than guessed on production.

| Query | Plan (measured) |
|---|---|
| PK lookup `WHERE path=?` | `SEARCH media USING INDEX sqlite_autoindex_media_1 (path=?)` ✓ |
| `_scan_root` per-root load `WHERE path=? OR path LIKE 'root/%'` | `SCAN media` (full table scan) |
| prefix LIKE alone `WHERE path LIKE 'root/%'` | `SCAN media USING COVERING INDEX sqlite_autoindex_media_1` (full index scan, **not** a range seek) |

Finding: the PK lookup is indexed as expected. The prefix-LIKE patterns do
**not** get an index range seek — SQLite's default case-insensitive LIKE
(`case_sensitive_like` off; the app never enables it) cannot be rewritten into
a binary index range, so every rescan full-scans `media` per configured root.
On a 50 k-row library that is one full scan per root per rescan — relevant to
the P3-F2 scale hypothesis. Candidate fixes (not implemented here — this is a
measurement ticket): an expression index on a normalized prefix column, or
`PRAGMA case_sensitive_like` plus a range rewrite (`path >= ? AND path < ?`).