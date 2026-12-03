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

## Repair plan — shipped

Everything below landed in one pass (frontend + one proxy endpoint); the boxes
mark what is *in the tree now*, not intent. Deviations are called out inline.

### Phase P0 — correctness

- [x] P0-1 Batch task: active-set counters + bytes/rate/eta. `index/total` is
      folded into the detail string (`12/48 · 2,1 MB/s · ~38 s`) so it does not
      collide with the panel's own `x/y` rendering
- [x] P0-2 Batch finish: `failed` + a working `Retry` when anything is
      failed/waiting; `retryAllFailed()` export
- [x] P0-3 Reason-based `notifyChange('progress'|'structure'|'storage')` +
      `patchDownloads()` / `patchDownloadBar()` / `patchStorageUi()`;
      `renderDownloads()` only on `structure`
- [x] P0-4 Per-row progress: percentage badge, `12,4 MB / 30 MB` sub-line, rate,
      ETA and a `.mu-dl-line` bar (`role="progressbar"`) — patched in place
- [x] P0-5 Quota/cap pause: `paused` status, `meta.paused = {reason, at}`,
      restored on `initOffline()`, honest task detail, one notification
- [x] P0-6 Cancel ≠ delete: `cancelDownload()` → `cancelled`, keeps the bytes
      (`_keepPartial` → parts stored after the abort), `deleteDownload()` stays
      the only byte-remover; `removeRow()` settles the batch
- [x] P0-7 “Pobierz na telefon” mirrors (`downloadPlaylist`, `pinned:false`);
      the sheet's single-track download keeps `pinned:true`
- [x] P0-8 LRU object URLs (6 + playback window, `revokeObjectURL`) and
      `storage.estimate()` sampled every 5 s while transferring
- [x] P0-9 `GET /api/music/thumb?url=` — same SSRF guard and redirect
      re-validation as `episode-audio`, images only, 5 MiB cap, `private` cache;
      `storeCover()` uses it for remote art

### Phase P1 — controls

- [x] P1-1 Sticky summary bar in Pobrane (`12/48 · 34 MB z 120 MB · 2,1 MB/s ·
      ~38 s` + `Wstrzymaj`/`Wznów`/`Ponów`), the same actions in Settings,
      `_paused` persisted in `meta`
- [x] P1-2 Row sheet: `Anuluj pobieranie` / `Wstrzymaj wszystkie pobrania` /
      `Wznów pobieranie` / `Usuń z urządzenia` — four distinct outcomes
- [x] P1-3 Priority queue: `offline.prioritise(playbackKeys())` on every
      `track`/`queue` engine event (no separate call in `openPlaylistById` —
      the queue event covers it) and the playback window is protected from the
      mirror and from URL eviction
- [x] P1-4 `Ponów` (retry-all) + filter chips `Wszystko | Kolejka | Błędy |
      Przypięte` + `▶ Odtwórz pobrane`. Grouping by playlist was **not** added —
      the filters plus the pinned tag cover the same need with less markup
- [x] P1-5 Orphan sweep on start (25 rows/start, `verified` flag), mirror skips
      the playback window and cancelled rows, one `refreshStorage()` + one
      `structure` notify per sync
- [x] P1-6 User cap: `ethos.music.maxBytes` → pause with `reason:'cap'`,
      Settings input in MB (`QUOTA_STOP` stays the hard floor)

### Phase P2 — polish & data hygiene

- [x] P2-1 Rate/ETA by EMA over a ~2 s window, reset when the transfer stalls
      (`rate=0` after 3× the window)
- [x] P2-2 Downloads totals (tracks, bytes, play time is not needed on a phone
      list) and `▶ Odtwórz pobrane`. **Sorting was not added** — rows keep the
      newest-first order
- [x] P2-3 Empty/error copy: offline + no downloads explains the problem;
      a paused queue names the reason (quota / cap / manual)
- [x] P2-4 Stable keys (id → `u:<fnv(file_url)>` → `t:<fnv(title|artist)>`) with
      an idempotent re-key pass in `initOffline()` (rows, audio blobs, `#part:`
      records, de-duplication). No DB version bump: the stores are unchanged
- [x] P2-5 `prefers-reduced-motion` on the row bar; the progress line is a
      `role="progressbar"` with `aria-valuenow` instead of an `aria-live` badge
      (a live region firing 4×/s would be hostile to screen readers)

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

## Pliki nie giną po czyszczeniu danych (2.51.3)

Telefon trzyma audio w OPFS + metadane w IndexedDB, więc **wyczyszczenie danych witryny**
(„Clear browsing data → Cookies and other site data”, reinstalacja PWA na Androidzie) usuwa
pobrane pliki. Wcześniej mirror po prostu ściągał wszystko od nowa z YouTube — teraz:

1. **Odtwarzanie z NAS zamiast pobierania.** `music.js` ładuje indeks biblioteki NAS
   (`GET /api/music/library`, cap 5000 wpisów) i przekazuje go do `offline.setNasLibrary()`.
   Gdy brakuje pliku na urządzeniu, `runDownload()` bierze `/api/music/library-file?name=…`
   (LAN, bez yt-dlp), a wiersz dostaje `source: 'nas'` i plakietkę „z NAS”. Brak kopii na
   NAS → dotychczasowy `/api/music/stream`.
2. **Nic nie pobiera się po cichu.** `ethos.music.offline.count` w localStorage pamięta, ile
   plików urządzenie miało. Jeśli jest ich zero, a licznik > 0, `downloadsLost()` wstrzymuje
   automatyczny mirror i widok „Pobrane” pokazuje kartę **„Pobrane pliki zniknęły”** z
   akcjami **Odtwórz z NAS** / **Pobierz od nowa**. Wybór (`acknowledgeLost()`) zdejmuje kartę,
   a pierwszy udany transfer znów ją uzbraja na przyszłość.
3. **Trwałe magazynowanie widać.** `navigator.storage.persist()` było proszone po cichu;
   teraz Diagnostyka i „Pobrane” pokazują „Trwałe przechowywanie: tak/nie” z przyciskiem
   **Ustaw trwałe przechowywanie** (oraz pasek ostrzegawczy powyżej 50 MB, raz).
4. **Ręczne usunięcia są trwałe.** Anulowane/usunięte klucze lądują w `ethos.music.removed`
   (localStorage, cap 500) i mirror oraz „Sprawdź pobrane” ich nie wskrzeszają — czyszczenie
   *historii* (localStorage przeżywa) nie przywraca tego, co użytkownik sam skasował.

Testy: `tests/test_music_pwa.py` (96/96) — adopcja z NAS (`library-file`, zero streamu dla
tego utworu), fallback na stream, nagrobek po anulowaniu, rozpoznanie „plików zniknęły” bez
pobierania i odbudowa przez „Odtwórz z NAS”.

## Katalog biblioteki nigdy w danych aplikacji (2.51.4)

Odinstalowanie pakietu z opcją usunięcia danych czyści `<DATA_DIR>/packages/data/<id>`.
Gdyby `download_dir` wskazywał w to miejsce, aktualizacja/odinstalowanie zabrałoby całą
bibliotekę muzyki — dlatego:

- `POST /api/music/config` odrzuca ścieżkę wewnątrz `<DATA_DIR>` (422, „Katalog muzyki nie
  może leżeć w katalogu danych EthOS…”), także dla admina;
- `music_library.music_dir()` przy starym/ręcznie edytowanym configu, który i tak wskazuje
  w `<DATA_DIR>`, loguje ostrzeżenie i używa domyślnego `~/Music/Ethos` zamiast ryzykować
  pliki obok stanu aplikacji.

Test: `tests/test_music_library_path.py` (6/6) — domyślny katalog poza DATA_DIR, odrzucenie
ścieżki pakietu i samego DATA_DIR, akceptacja zwykłego folderu, fallback dla zatrutego configu.

## Odinstalowanie pakietu `ethos-music` (sprawdzone 2.51.4)

Pakiet jest `files`-only (jeden `frontend/app.js` + ikona), więc odinstalowanie usuwa tylko
jego pliki i manifest. Biblioteka muzyki leży poza pakietem: `<DATA_DIR>/users/<konto>/music_config.json`
trzyma `download_dir`, a same pliki leżą w tym katalogu (domyślnie `~/Music/Ethos`). Usunięcie
pakietu **nie dotyka** ani configu, ani plików — po ponownej instalacji lista „Pobrane na NAS”
jest taka sama. Jedyny wyjątek (katalog wskazany w `<DATA_DIR>/packages/data/<id>`) jest teraz
zablokowany przy zapisie configu i łapany fallbackiem w `music_dir()`.

## Telefon po „wyczyść historię + dane witryn” (2.51.6)

Czyszczenie **historii razem z danymi witryn** usuwa też localStorage, więc znacznik
`ethos.music.offline.count` z 2.51.3 znikał i mirror startował od zera. Teraz decyduje
**jednorazowa zgoda urządzenia**:

- `ethos.music.offline.mirrorAck` w localStorage; brak tej zgody + zero pobranych plików =
  `needsMirrorDecision()`. `syncPlaylists()` wtedy **nic nie pobiera**, a widok „Pobrane”
  pokazuje kartę z trzema wyborami: **Odtwórz z NAS**, **Pobierz z YouTube**,
  **Nie pobieraj na to urządzenie** (wyłącza auto-pobieranie). Instalacja, która ma pliki,
  dostaje zgodę automatycznie i działa jak dotąd.
- `POST /api/music/device-state {count}` zapisuje w configu `device_count`/`device_at`;
  `GET /api/music/config` je zwraca. Dzięki temu karta po pełnym wyczyszczeniu mówi
  „na tym koncie było ostatnio N utworów”, a nie tylko „pobrać?”.
- Testy: `tests/test_music_pwa.py` **100/100** — czysty kontekst (jak po czyszczeniu) pyta
  i nie pobiera; „Odtwórz z NAS” odbudowuje pliki przez `library-file`; API przyjmuje licznik.

## Zmniejszanie całej biblioteki (2.51.8)

Nowe pobrania są już lekkie (silnik 1.1.0: wyłącznie audio, 128 kbps, >60 MB → 96 kbps), ale
stare pliki zostawały. `POST /api/music/library/optimize {threshold_mb, bitrate}` uruchamia
zadanie w tle (`services/music_optimize.py`):

- bierze każdy plik audio z biblioteki użytkownika **powyżej progu** (domyślnie 8 MB),
- konwertuje do AAC (`96` lub `64` kbps) do pliku tymczasowego, a `os.replace` wykonuje się
  **tylko** gdy ffmpeg się powiódł i wynik jest mniejszy — oryginał nigdy nie ginie bez zamiennika,
- zostawia `*.meta.json` (dopisuje `optimized_bitrate`, `optimized_from_bytes`, `size`),
- pomija pliki spoza katalogu biblioteki (także przez symlinki) i pliki poniżej progu,
- jedno zadanie na raz (`409` przy drugim), postęp w `GET /api/music/library/optimize`
  (`total/done/failed/saved/current`), na końcu unieważnia cache listingu.

UI: karta **„Zmniejsz bibliotekę NAS”** w Ustawieniach pakietu `ethos-music` (1.19.0) oraz
przycisk **„Zmniejsz pliki”** w zakładce NAS w `/music`. Test: `tests/test_music_optimize.py`
(10/10 — próg, konwersja w miejscu, sidecar, `saved`, plik poniżej progu nietknięty, 422 dla
nieobsługiwanego bitrate).
