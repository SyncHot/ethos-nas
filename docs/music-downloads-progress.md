# Music PWA — offline downloads & download progress: repair plan

Scope: `frontend/static/music/**` (the phone player, `/music`) plus the two core
helpers it drives — `frontend/static/core/progress.js` and
`frontend/static/core/background-download.js`. Baseline spec: `docs/music-pwa.md`.
No desktop Music window change, no API contract change (one new optional proxy
endpoint, see P0-9).

Audit of the current code (2025-11 file state) found eight defects in the
download path and a set of UX gaps. The single theme: **the engine knows a lot
about a transfer (bytes, status, retries) but almost none of it reaches the
screen, and what reaches the screen re-renders the whole view four times a
second.** Plan = fix the plumbing first (P0), then add the controls users expect
(P1), then polish (P2).

## Findings

| # | Severity | Symptom | Where |
|---|---|---|---|
| F1 | P0 | Progress card is item-count only and counts **all** tracks ever downloaded: a library with 300 done rows starts a 1-track download at 99 % and never shows bytes. `core/progress.js` already supports `bytesDone`/`bytesTotal`/`index`, music never passes them. | `offline.js:847-871` |
| F2 | P0 | Batch finishes as **`done` (“Gotowe — gra bez sieci”) even when rows failed**, and the shared panel's Retry button is never offered (`startTask({retry})` unused). | `offline.js:867-871` |
| F3 | P0 | Every progress tick calls `notifyChange()` → `onChange` → `renderView()` (full DOM rebuild) + `updatePlaylistBadges()` + `hydrateCovers()`. With 4 parallel tracks at the 250 ms budget that is ~16 full rebuilds/s: scroll jumps, the `⋮` tap misses, and every rebuild re-requests remote cover art. | `offline.js:33, 184-188, 532, 572` → `music.js:401-405, 1126-1155` |
| F4 | P0 | A downloading row shows the static word “pobieranie” — no %, no bytes, no bar. `row.bytes` / `row.bytes_total` are already maintained in IDB, just never rendered. | `music.js:1117-1123, 1149` |
| F5 | P0 | Quota pause: `_paused` is in-memory only, queued rows stay `queued` (“w kolejce” forever), the task row keeps spinning, and after a reload the reason is gone (rows look stalled). | `offline.js:439-465, 604-620` |
| F6 | P0 | Cancelling is deleting: `removeRow()` drops the row **and** the bytes, so “cancel” cannot be retried; deleting the last queued item with nothing in flight never settles the batch task. | `offline.js:392-406, 943-990` |
| F7 | P0 | “Pobierz na telefon” calls `downloadTrack()` for every track → `pinned: true` → the playlist mirror (`syncPlaylists`) will never delete anything again, contradicting the documented rule “removing from all playlists deletes the audio”. | `music.js:1733-1738`, `offline.js:353-368` |
| F8 | P1 | `_urls` keeps an object URL (and the Blob behind it) for every track ever played; `storage.estimate()` is sampled only on init/finish, so the meter freezes during a long transfer. | `offline.js:254-282, 195-205` |
| F9 | P1 | `storeCover()` fetches `i.ytimg.com` art with `mode: 'cors'`; when CORS fails the cover is silently dropped and the Downloads list shows broken images offline. | `offline.js:641-660` |
| F10 | P1 | Keys are `${id}\|${title}`: a server-side title change re-downloads a track that is already on the device and orphans the old Blob. | `api.js:33-35` |

## Target design

### One row, one truth

`offline.js` owns the transfer; the UI only paints. A row becomes:

```js
{ key, kind, track, status,       // queued | downloading | paused | waiting | done | failed | cancelled
  bytes, bytes_total,             // live
  rate, eta,                      // NEW: bytes/s (EMA) + seconds left, 0 when unknown
  parts, pinned, error, added_at, completed_at, bg_tag }
```

Statuses `paused` and `cancelled` are new and are **not** deletion: bytes stay,
`resumeDownloads()` continues from `parts` (Range resume already works).

### Change notifications carry a reason

`notifyChange(reason, key)` with `reason ∈ {progress, structure, storage}`:

* `progress` — only `bytes/rate/eta` changed → the UI **patches in place**
  (`[data-dl-key]` text + `.mu-dl-fill` width + header numbers, ~16 DOM writes);
* `structure` — a row appeared/vanished/changed status/pinned → full
  `renderDownloads()`;
* `storage` — `storageInfo()` refreshed → meter only.

`music.js` keeps a signature (`keys + statuses + pinned`) so a progressive
refresh can never be mistaken for a structural one.

### Batch task = this batch

`ensureTask()` snapshots **only the active set** (queued/downloading/waiting/
paused) and grows when new rows are enqueued mid-run (`_batchTotal += 1`) and
shrinks when a row is deleted. Per tick:

```js
task.update({
  index: batchDone, total: batchTotal,           // → “12/48”
  bytesDone, bytesTotal,                         // → “34 MB / 120 MB”
  percent,                                       // bytes-based when a total is known
  detail: `${rate}/s · ~${eta}`                  // rate/eta only when known
});
```

Finish: `done` when nothing is left; otherwise `finish('failed', {detail: '3 nie
pobrało się', retry: retryAllFailed})` so the shared panel shows its Retry
button. Quota pause keeps the task `running` with `detail: 'Wstrzymane — brak
miejsca'` and marks every queued row `paused`.

## Repair plan

### Phase P0 — correctness (one PR, no new screens)

- [ ] P0-1 Batch task: active-set counters + bytes/rate/eta + `index/total`
      (`offline.js:847-871`)
- [ ] P0-2 Batch finish: `failed` + `retry` callback when anything is
      failed/waiting; `retryAllFailed()` export (`offline.js:867`)
- [ ] P0-3 Reason-based `notifyChange` + `patchDownloadRows()` in `music.js`;
      `renderDownloads()` only on `structure` (`offline.js:184`, `music.js:399-405`)
- [ ] P0-4 Per-row progress: `badgeFor()` returns `42 %` / `12,4 / 30 MB` while
      downloading, plus a `.mu-dl-fill` bar under the row (reuse `.mu-meter`
      tokens; new `data-testid="music-dl-row-*"`) (`music.js:1117-1155`,
      `css/music.css:403-410, 650`)
- [ ] P0-5 Quota pause: `paused` status for queued rows, persisted
      `meta.paused = {reason}`, restored on `initOffline()`, honest task detail,
      one notification (already `_quotaNotified`) (`offline.js:403-465`)
- [ ] P0-6 Cancel ≠ delete: `cancelDownload(key)` → status `cancelled`, keep
      `parts`, abort controller/BG fetch; `deleteDownload()` stays the only
      byte-remover; `removeRow()` settles the batch (`offline.js:943`)
- [ ] P0-7 “Pobierz na telefon” mirrors instead of pinning (`{pinned:false}`),
      and shows the resulting queue state; the sheet's single-track download
      keeps `pinned:true` (`music.js:1733`, `offline.js:353`)
- [ ] P0-8 `_urls` LRU (keep current + queue + 4) with `revokeObjectURL`, and
      `refreshStorage()` every 5 s while downloading (`offline.js:254, 195`)
- [ ] P0-9 Offline covers: `GET /api/music/thumb?url=` — same SSRF guard and
      redirect re-validation as `episode-audio`, image content-types only, 5 MiB
      cap, no disk write; `storeCover()` goes through it when `artUrl` is remote
      (`backend/routers/music.py`, `offline.js:641`)

### Phase P1 — controls users expect

- [ ] P1-1 Manual pause/resume everywhere: sticky summary bar at the top of
      Pobrane (`12/48 · 34 MB z 120 MB · 2,1 MB/s · ~38 s` + `Wstrzymaj` /
      `Wznów`), the same action in Settings, `_paused` persisted in `meta`
- [ ] P1-2 Row sheet: `Wstrzymaj` / `Wznów` / `Anuluj` / `Usuń z urządzenia` —
      four distinct outcomes, cancel keeps the row resumable (`music.js:1301`)
- [ ] P1-3 Priority queue: the playing track and the open playlist jump the
      queue (`offline.prioritise([...keys])` called from `wireEngine()`'s
      `track` handler and from `openPlaylistById`)
- [ ] P1-4 `Ponów wszystkie` + filter chips in Pobrane
      (`Wszystko | Kolejka | Błędy | Przypięte`) and per-playlist grouping
- [ ] P1-5 Orphan sweep: on start, rows whose `blobs` record is missing/empty
      are re-queued (count in the log, no notification); `syncPlaylists`
      cleanup refuses to delete the current/next track and does one
      `refreshStorage()` + one `structure` notify at the end
- [ ] P1-6 Optional user cap: `ethos.music.maxBytes` → pause with
      `reason:'cap'` before quota, Settings input in MB (`QUOTA_STOP` stays as
      the hard floor) — closes the open TODO item in `docs/music-pwa.md`

### Phase P2 — polish & data hygiene

- [ ] P2-1 Speed/ETA smoothing (EMA over 2 s, `rate=0` after 3 s without
      chunks so a stalled transfer reads as stalled, not as 0 %)
- [ ] P2-2 Downloads view: totals (tracks, bytes, play time), sort by
      added/size/title, “play all downloaded” reusing the existing queue
- [ ] P2-3 Empty/error copy: offline + no downloads explains HTTPS/install;
      paused-by-quota offers `Zarządzaj pobranymi`
- [ ] P2-4 Stable keys `id || sha1(file_url)` with an IDB v1→v2 migration that
      rewrites `rows`/`blobs` keys and de-duplicates (F10) — ship alone, guarded
      by a migration test
- [ ] P2-5 `.mu-dl-fill` respects `prefers-reduced-motion` (no transition) and
      the row badge has `aria-live="polite"` throttled to 1 s

## Files touched

| File | Change |
|---|---|
| `frontend/static/music/offline.js` | batch accounting, reasons, rate/eta, paused/cancelled, cancel vs delete, LRU, thumb proxy, priority queue, cap |
| `frontend/static/music/music.js` | `patchDownloadRows()`, per-row %, sticky bar, row actions, filters, priority calls |
| `frontend/static/music/player.js` | call `offline.prioritise()` on track change (P1-3) |
| `frontend/static/css/music.css` | row progress bar, sticky bar, filter chips/tokens only |
| `backend/routers/music.py` | `GET /api/music/thumb` (SSRF guard reuse) |
| `frontend/sw.js` / `docs/music-pwa.md` | precache unchanged; doc + limits table + status boxes |
| `tests/test_music_pwa.py`, `tests/test_music_episode_proxy.py` | new guards |

## Tests

`tests/test_music_pwa.py` already mocks `/api/music/*` with Playwright and has a
`mode['offline']` switch, so the new checks fit the same harness:

1. **per-row progress** — a throttled audio route: while downloading, the row
   shows a percentage and a fill width between 1 and 99; after completion the
   row is `done` with bytes.
2. **no rebuild storm** — hold a scroll position / keep a sheet open while the
   transfer runs: the row node identity (`data-dl-key`) and `scrollTop` survive
   (fails today).
3. **batch bytes** — the task row contains `MB /` and the count is the batch, not
   the library (seed 3 old done rows first).
4. **failed batch** — one route answers 500 permanently → the task ends
   `is-failed` with a visible Retry, and clicking it re-queues the row.
5. **pause/resume** — `Wstrzymaj` stops traffic (no new requests), the state
   survives a reload, `Wznów` resumes from `Range: bytes=<done>-`.
6. **cancel ≠ delete** — cancel keeps the row with `bytes > 0`; delete drops the
   Blob records (`blobs` store has no key, no `#part:` keys).
7. **mirror not pin** — after “Pobierz na telefon” + removing the track from the
   playlist, the audio is gone (today it stays because everything is pinned).
8. `tests/test_music_episode_proxy.py` — `/api/music/thumb` rejects private
   hosts, non-image types, oversize bodies and redirects to a private host.

## Risks / non-goals

* Reason-based notifications touch the one callback the desktop shell never
  uses (`initOffline` is PWA-only) — no cross-app impact.
* `paused`/`cancelled` rows must survive `syncPlaylists()`: a cancelled row is
  re-queued by the next mirror pass (it is still in a playlist). Rule: mirror
  re-queues only rows older than 30 s or with `cancelled_at` older than the last
  explicit cancel, otherwise a user cancel is undone instantly.
* No encryption, no per-playlist pinning UI, no downloads-on-desktop changes.

## Release

After P0 lands: `APP_VERSION` bump, `CHANGELOG.md` section, signed index via
`scripts/ethos-release publish` (`release-tag-changelog` skill), then P1/P2 the
same way per PR. Guards: `run_tests.py`, `tests/test_music_pwa.py`,
`tests/test_pwa_assets.py`, `tests/test_frontend_modules.py`.
