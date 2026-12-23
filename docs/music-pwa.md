# Music PWA (`/music`) — the phone player

Installable web app that **replaces the EthOS Music Android APK**: search,
playlists, likes, history, podcasts, radio and the full player, with the same
account and library as the desktop Music package. Everything that belongs to a
playlist is **downloaded to the device** and plays without the NAS.

- URL: `/music` (and `/music/`)
- Manifest: `/manifest-music.webmanifest` (`id`/`scope`/`start_url` = `/music`)
- Service worker: `/sw.js` (scope `/`), shell cache `ethos-shell-v7`
- API: `/api/music/*` (JWT), the same endpoints the desktop app and the retired
  APK used

> Repair plan for the download path — per-row progress, pause/cancel, byte
> accounting, playlist mirroring: `docs/music-downloads-progress.md`.

## Why a separate page

The desktop shell is a window manager; a phone needs a thumb-sized player. The
page is a standalone document like `/notes` and `/videos`: it loads before the
user has a token, pins as an app and starts offline. The desktop Music window
(the `ethos-music` package) is untouched and shares state through the NAS.

## Routes and auth

`/music`, `/music/` and `/manifest-music.webmanifest` are **exact** public paths
in `backend/main.py` (see the `public_paths` note in `AGENTS.md`). The page asks
for the NAS login and stores the normal desktop JWT in `localStorage`; every
`/api/music/*` call carries it. `?view=search|downloads|library|radio|podcasts|settings`
opens a view directly (used by the manifest shortcuts).

**Install over HTTPS.** Service workers and durable storage exist only in a
secure context: open the page on the NAS hostname with a TLS certificate (or
`localhost`) and use the browser's “Install app” / “Add to Home screen”. Plain
`http://192.168.x.x:9000/music` still streams, but downloads are refused by the
browser and no icon can be pinned.

## Device downloads

> 2.51.7: strona telefonu **wyłącza pływający panel zadań** (`window.__ethosProgressNoPanel`);
> postęp „Pobierz na NAS” i pobrań na urządzenie widać w wierszach i w pasku nad dolną
> nawigacją, nie w desktopowym okienku „Zadania”.
>
> Od 2.51.3 brakujący plik jest najpierw szukany na NAS (`/api/music/library-file`) i tylko
> w ostateczności pobierany ze streamu; wyczyszczone dane nie uruchamiają mirrora bez decyzji
> użytkownika. Szczegóły: `docs/music-downloads-progress.md`.

The rule matches the Android app's `OfflineStore`:

- **every track in any playlist is downloaded** to the device;
- removing the track from **all** playlists deletes its audio from the device;
- podcast episodes are downloaded on demand and never auto-deleted.

The list is refreshed whenever the app comes back to the foreground (throttled
to once per 15 s) and when the connection returns, so a playlist edited on the
desktop starts downloading on the phone without reopening the app.

Every playlist shows how much of it is already on the device: a badge on the
card (Home and Library) and a counter + meter in the playlist header —
`✓ 12/12` when complete, `↓ 4/12` while some tracks are missing or queued. It
updates in place while downloads run, and each row keeps its own `offline` tag.

**Parallel downloads.** Four tracks are fetched at once by default; Settings →
„Równoległe pobierania” offers 1/2/4/6. Each slot carries only the audio — the
cover is stored afterwards, outside the queue — and the UI repaints at most
four times a second per track instead of on every chunk. The NAS resolves and
proxies every stream independently (the engine is a threaded loopback server),
so a playlist is limited by the link, not by the client.

**Background Fetch.** On Chromium the transfer is handed to the browser
(`core/background-download.js`): it continues after the app is switched away or
closed, shows a system progress notification, and `sw.js` writes the finished
Blob into `ethos-music-db` (`blobs`) plus a result marker that `initOffline()`
applies on the next start. iOS Safari and Firefox have no such API, and a
refused or stalled job falls back to the in-page resumable transfer described
below — hence the hint in the Downloads view.

**Expired session offline.** When the JWT expired and the device is offline,
`/music` opens directly in **Pobrane** instead of the login wall: downloaded
tracks play from IndexedDB and every server-backed view stays disabled. Once the
connection returns the page reloads so the normal sign-in runs.

**NAS restart mid-transfer.** Network errors and 5xx are not track failures:
the row waits with a 5 s → 2 min backoff, and `online` / returning to the tab
retries immediately. Only a permanent 4xx fails the row.

### Liked is the playlist „Polubione”

There is no separate liked list any more: the heart adds the track to a real
playlist with the fixed id `liked` and the name **Polubione**, which is why it
downloads like any other playlist. The server keeps the legacy `liked` array
identical to the playlist so the desktop Music window and old clients still see
their hearts; `GET /api/music/state` materialises the playlist for accounts that
only had likes, and asking `POST /api/music/playlists` for a playlist called
„Polubione” returns that same object instead of creating a duplicate.

Storage is **IndexedDB**, not Cache Storage: `ethos-music-db` keeps metadata in
`rows`, audio/cover Blobs in `blobs` and small state (library snapshot, episode
positions) in `meta`. A downloaded track plays from an object URL, so `<audio>`
seeks natively and the service worker keeps its “no `/api/*`, no `Range`” rule.
Videos use Cache Storage + a synthesized `206` handler because a film is one big
file; a track is a few megabytes and IDB is the simpler, safer fit.

**Resumable transfers.** Both audio proxies forward `Range`, so an interrupted
track continues where it stopped: every attempt stores its bytes as one
`blobs` record (`<key>#part:<n>`) and the row keeps the part sizes, the next
attempt asks for `bytes=<done>-`, and the pieces are concatenated with
`new Blob([…])` once the last byte arrives (references only, no copy). A reload,
an expired YouTube stream URL or a dropped connection resumes; a `200` (proxy
stripped the Range) or `416` (upstream changed) restarts the track cleanly, and
two attempts without progress fail the row so the queue cannot spin. Partial
records are removed on completion, delete and cancellation.

| Download source | Endpoint |
|---|---|
| track already in the NAS library | `/api/music/library-file` (finite file) |
| track streamed from YouTube | `/api/music/stream` (Range proxy) |
| podcast episode | `/api/music/episode-audio?url=…` (SSRF-guarded proxy) |
| cover art (stored next to the audio Blob) | `/api/music/thumb?url=…` (SSRF-guarded image proxy) |

The episode proxy exists because podcast CDNs usually send no CORS headers, so a
browser cannot read the body into a Blob. It validates the host (public
addresses only), re-validates **every redirect hop**, forwards `Range`, refuses
non-audio content types, caps the payload at 400 MiB and writes nothing to disk.

`/api/music/thumb` is the same guard for artwork: YouTube (`i.ytimg.com`) and
podcast CDNs send no CORS headers either, so `fetch()` in the page cannot read a
cover into a Blob — without the proxy every downloaded track lost its cover the
moment the app went offline. Images only, 5 MiB cap, `private` caching.

## Download controls

The Downloads view (`?view=downloads`) owns the whole queue:

- **sticky summary bar** — `12/48 na urządzeniu · 34 MB z 120 MB · 2,1 MB/s ·
  ~38 s` plus `Wstrzymaj` / `Wznów` and `Ponów` when something failed;
- **pause / resume** — `meta.paused` survives a reload, so a paused queue comes
  back paused instead of looking stalled; in-flight tracks finish, nothing new
  starts;
- **cancel ≠ delete** — `Anuluj` keeps the row *and* the bytes it already has, so
  `Wznów` continues with `Range: bytes=<done>-`; only `Usuń z urządzenia` frees
  the space;
- **per-row progress** — percentage badge, `12,4 MB / 30 MB`, transfer rate and
  ETA, drawn by patching the row in place (no list rebuild while bytes move);
- **filters** — `Wszystko / Kolejka / Błędy / Przypięte` plus `▶ Odtwórz pobrane`;
- **priority** — the playing track and its queue jump to the front of the
  download queue (`offline.prioritise`) and are never evicted from the object-URL
  cache or removed by the playlist mirror;
- **failed batch** — the shared task panel ends `failed` with a working `Retry`
  instead of claiming “Gotowe”.

Rows keep one of `queued | downloading | paused | waiting | done | failed |
cancelled` in IndexedDB; `waiting` is the backoff state after a network error.

| Limit | Value |
|---|---|
| concurrent downloads | 4 by default (Settings: 1/2/4/6) |
| progress repaint | at most 4×/s per track (bytes/rate/ETA patched in place) |
| pause threshold | usage > 92 % of `storage.estimate().quota`, or the optional user cap |
| persistence | `navigator.storage.persist()` on start |
| interrupted download | resumed with `Range: bytes=<done>-` (partial chunks in `blobs`) |
| object URLs kept | 6 recent + the playback window (LRU, `revokeObjectURL`) |

Progress uses the global `core/progress.js` task panel with **bytes**, not the
number of rows ever downloaded: `index/total` is this batch, `bytesDone` /
`bytesTotal` come from the live rows, and the detail line carries the rate and a
rough ETA. A full disk (or the user cap) pauses the queue and emits one
Notification Center warning instead of failing every track.

**Row-level bar.** Each download row also carries a small inline
`role="progressbar"` indicator (percentage, bytes, rate, ETA patched in place).
It is the one documented exception to the “only `core/progress.js` renders a
progressbar” guard (`tests/test_progress_ui.py`): the batch itself still reports
to the global task panel, and the row bar must never grow into a second panel.

**Row keys.** A row is keyed by `id` (`i:<id>`), then by a hash of `file_url`
(`u:<hash>`), then title+artist. The title is deliberately not part of the key for
a track that has an id — a rename used to look like a new file (double download,
orphaned Blob). `initOffline()` re-keys rows written by an older client, so the
migration is idempotent and free after the first start.

## Player

- `<audio>` + **Media Session** (lock-screen metadata, hardware keys, position
  state) — the web equivalent of the Android foreground service.
- Queue (reorder ↑/↓, jump, remove, clear, „Zapisz jako playlistę”), shuffle,
  repeat (off/one/all), like toggle.
- **Rate** 0,5–3× per kind (`ethos.music.rate`: tracks 1,0, episodes
  1,25) with a **per-podcast override** (`ethos.music.rateByPodcast`, chip in the
  podcast header), applied on every track change and carried in the saved session.
- **EQ + normalisation**: a lazy WebAudio graph (`MediaElementSource → 5 peaking
  filters at 60/250/1k/4k/12k Hz → DynamicsCompressor → gain`), presets
  Płasko/Bas/Wokal/Góra (±12 dB), off by default, persisted in `ethos.music.eq`.
  The graph is only created when EQ or normalisation is on, so a suspended
  AudioContext can never silence normal playback.
- **Sleep timer** sheet: 15/30/45/60/90 min, „koniec utworu”, custom 5–120 min and
  **„po N utworach”** (1–10) — the last 10 s fade out through the gain node.
- **A–B loop**: two chips in the player set the markers and loop the range (tap
  `A–B ✕` to clear); **„Pomiń intro”** per podcast (`ethos.music.skipIntro`,
  seconds, cap 300) seeks past the intro when an episode starts.
- **Podcast skip** `−15 s` / `+30 s` (episodes only) and „Oznacz jako
  przesłuchane” (resume position = duration) with a `przesłuchane` badge.
- Mini player: prev/play/next, **seekable** bar, swipe up to expand; the full
  player closes on swipe down or `Escape`.
- A downloaded copy is preferred; if the stream breaks mid-track the engine
  switches to the local Blob instead of stopping.
- Niepobrany odcinek podcastu gra przez same-origin proxy NAS
  `/api/music/episode-audio?url=…` (z tokenem), a nie bezpośrednio z CDN — CSP
  `media-src 'self' blob: …` blokuje zewnętrzne `<audio src>` (#384).
- The session (queue, index, position, modes, rate) survives a reload in
  `ethos.music.session`; a restored session waits for the first play so opening
  the app never triggers a yt-dlp run.
- Every play reports `POST /api/music/history` (once per track per 30 min, never
  offline) and mirrors the entry locally, so „Ostatnio odtwarzane” on Home is
  live even without a refresh.
- Podcast episodes remember their position (`meta.pos:<key>`) and resume.
- Radio is live: no seek, no history entry, `● NA ŻYWO` badge. HLS stations use
  `/static/vendor/hls.min.js` when the browser has no native HLS support.

## Shell, theme and tablet

One `ui.net` state (`online | nas-down | offline`) drives the `#mu-net` pill and
 the banner under the top bar. `navigator.onLine` covers the link; a failed
request downgrades to `nas-down`, and a plain `fetch('/api/system/status')`
probe (2xx **or** 401 = reachable — it deliberately avoids `apiFetch`, whose 401
path reloads the page) upgrades it again: every 30 s when healthy, every 5 s
while degraded, immediately on `online` and when the tab becomes visible. A
hidden tab does not poll.

The theme is `dark | light | auto` in `ethos.music.theme`; `auto` follows
`prefers-color-scheme` live. The shared `ethos-theme` key keeps storing only
`dark`/`light`, so the desktop shell can never read `auto`.

| Width | Layout |
|---|---|
| < 900 px | top bar + 6-tab bottom nav + mini player above it (unchanged phone layout) |
| ≥ 900 px | left rail (7 entries, `Pobrane` included), content centred at ≤1080 px, 3–4 column grids, mini player as a wide bar, player as a centred dialog |
| ≥ 1200 px | content ≤1200 px, player as a right side panel |

Accessibility: `:focus-visible` rings everywhere, 44 px minimum hit areas,
`aria-current` on the active tab, `role="tablist"` on the filters, `Escape`
closes the player/sheet, progress bars carry `aria-valuenow`/`aria-valuetext`,
safe-area insets on the shell and the sheet, and `prefers-reduced-motion`
disables shimmer/transition animations.

## Offline-first

- **Local search**: every query also searches the downloaded rows
  (`offline.searchLocal`, case/diacritic-insensitive, AND-ed tokens) and shows them
  as „Na tym urządzeniu”. When the NAS is unreachable that is the only section, and
  a failed server search falls back to it instead of a dead end.
- **„Pobrane”**: search field, sort (`Najnowsze | A–Z | Rozmiar`), filters,
  and **„Tylko z urządzenia”** — the engine skips queue items that are not on the
  device and reports the count once (`skip-missing`).
- **Biblioteka**: `Ostatnia synchronizacja HH:MM` + `Odśwież`; shared playlists
  explain that they need a connection instead of rendering an empty card.
- **Radio / podcasty**: radio says it is live-only (favourites listed, disabled);
  podcasts list the downloaded episodes and disable feed refresh.
- Skeleton rows while a view loads, `.mu-error` with a working retry when it
  fails — no view can get stuck on a spinner.

## Durability: downloads that stay

The audio itself lives in the **Origin Private File System** (`audio-store.js`),
not in IndexedDB: playback reads a real `File` (streamed by the browser) instead
of copying a Blob through memory, and `navigator.storage.persist()` is requested
at start and shown in Settings. `IndexedDB` keeps only the manifest (`rows`) and
the covers; `meta.audioStoreVersion` records the one-time migration, which
copies a blob, verifies its size and only then deletes it (interrupting it is
safe — it resumes on the next start).

A phone PWA **cannot** own a folder in the device's storage: Chrome for Android
does not implement the File System Access pickers (desktop-only). What can be
made durable is the app's own storage, and that is what this does:

- **nothing is deleted automatically** — a track that leaves every playlist is
  marked `orphan` and kept; ``Konserwacja`` (``?view=maintenance``) lists orphans
  with their sizes and frees space only on request (``🔒`` keeps, ``🗑`` deletes);
- **„Sprawdź pobrane”** (`offline.verifyAll()`) checks every finished row against
  the storage and re-queues anything missing or truncated;
- the start-up sweep does the same for a few rows per boot (`verified` marks a row
  as checked), so a cleared cache heals by itself once the app is opened;
- the quota guard pauses and notifies instead of silently dropping files.

Storage state is visible in Settings: ``Trwałe na urządzeniu: tak/nie``, the
backing store (``OPFS``/``IndexedDB``), file count, orphan count and the last
verification result. Exporting real files to ``Downloads`` (single track / whole
playlist ZIP) is the next step; the browser cannot read those files back.


## Export to the phone

The browser cannot hand a PWA a folder on Android (no File System Access pickers),
so export writes a **real file into `Downloads`** and the user keeps it:

- **one track** — row menu → „Eksportuj do telefonu”: the page fetches the audio
  (stream proxy / `library-file` / episode proxy), then saves it as
  `Artist - Title.<ext>` through a blob URL;
- **a playlist** — „Eksportuj ZIP” in the playlist header calls
  `GET /api/music/export/zip?playlist_id=…` (JWT, or `?token=` for the anchor).
  The archive holds `NN - Artist - Title.ext`, **`playlist.m3u8`** (so any player
  imports the order) and a `README.txt` naming what was exported and what was
  skipped (tracks that never reached the NAS library).

Limits: 300 files / 2 GiB per archive (`413`), an empty playlist is `409`, an
unknown one `404`, and only **one export runs at a time** (`429` +
`Retry-After: 5`). The archive is built in a temporary file next to the library
and streamed with `FileResponse`; a background task removes it, so a 2 GiB ZIP
never sits in memory. `services/music_export.py` owns that logic.

**Transfer controls.** „Tylko Wi-Fi” pauses the queue when the connection type
is known not to be Wi-Fi/Ethernet (`reason:'wifi'`, auto-resume on
`connection.change`; an unknown type never blocks). „Ile utworów z playlisty
pobrać” (0 = wszystkie) caps the mirror per playlist, and every playlist shows
its size (`12 utw. · 84 MB`) next to the offline counter.

## NAS library and server-side downloads

- `Biblioteka → Na serwerze` lists `GET /api/music/library` (200 per page, client
  side filter), plays through `library-file` (Range-capable) and reuses the row
  menu, so a file can be pulled onto the phone with the usual downloader.
- `Pobierz na NAS` on a playlist posts the YouTube ids to
  `POST /api/music/download-batch` (max 100) and polls
  `GET /api/music/downloads/progress` into a `core/progress` task that ends
  `done` / `failed` with counts; a 502 (engine missing) points at
  Packages → Music Engine.
- `Zapisz kolejkę jako playlistę` creates the playlist and adds each track.
- Moving a track up/down calls `PATCH /api/music/playlists/{pid}/order` with the
  whole `id|title` key list: unknown keys are ignored and tracks the client did
  not mention stay at the end, so a stale client cannot lose tracks. „Polubione”
  keeps its legacy `liked` array in the same order.
- `Zmień nazwę` calls `PATCH /api/music/playlists/{pid}` `{name}` (1–200 chars,
  404 unknown, 409 for „Polubione” which keeps its fixed name) and the playlist
  header carries a local search field that filters the rows in place.
- `Import M3U` pastes a list into a sheet and calls
  `POST /api/music/playlists/{pid}/import-m3u` `{content}` (1 MiB): entries are
  matched against the NAS library by file name, then by title; the response
  reports `added`, `matched` and `unmatched`, so nothing fails silently.
- **Rozdziały podcastów**: `podcast_service` carries `<podcast:chapters url>` per
  episode, `GET /api/music/chapters?url=` fetches it through the same SSRF guard
  as episode audio (JSON only, 1 MiB cap) and normalises `{startTime, title}` to
  `{start, title}`; the episode sheet lists them and tapping one starts the
  episode at that offset.
- `Podcast → Pobieraj nowe odcinki`: per-subscription preference stored on the
  device (`ethos.music.podcastAuto`); enabling it queues the newest few episodes
  and every later feed refresh queues only what is not on the device yet.
- `Podcast → Odcinki: ostatnie N`: when an episode finishes, the downloads of that
  subscription are pruned to the newest N (`ethos.music.keepPlayed`, 0 = keep
  everything, never touches pinned rows, tracks or orphans).
- The NAS library tab groups files by **artist** with a `▶ Wszystko (n)` header per
  group (the NAS library has no album tag, so artist is the only grouping).
- `GET /api/music/thumb` keeps covers available offline (SSRF-guarded proxy).

## Share target and diagnostics

**Share target.** The manifest declares `share_target` (`action: /music`, GET,
`title/text/url`), so “Udostępnij → EthOS Music” from YouTube, a podcast app or
the browser opens the PWA with the link. `/music?url=…&title=…` is parsed on
boot (`sharedYoutubeId` / `sharedTrack`): a YouTube id becomes a normal track, a
direct audio URL becomes a `file_url` track, anything else is refused with a
warning. The sheet offers play / download to the device / add to a playlist /
download to the NAS; the query string is then removed with
`history.replaceState` so a reload does not reopen the sheet.

**Diagnostics** (`?view=diagnostics`, also in the ⋯ menu): persistence state,
backing store (OPFS/IndexedDB), file/orphan/byte counters, quota usage, last
verification, boot timings (`navigation` entry), service-worker control, the
last few connection failures (a ring filled by `noteNetworkError`) and the app
version. “Kopiuj raport” puts the same data on the clipboard for a bug report.

### Playback phase timing (#304)

`frontend/static/music/perf.js` timestamps one playback attempt per track —
from `_playCurrent()` start to the first `playing` event — and logs the phases
once, in one line, with the track title/artist:

| Phase | Meaning |
|---|---|
| `resolveMs` | request start → stream source resolved (`audio.src` assigned; includes the offline-copy lookup) |
| `firstByteMs` | request start → first `progress` event on the `<audio>` element (≈ first audio bytes received) |
| `canplayMs` | request start → `canplay` (enough data buffered to start) |
| `playMs` | request start → `playing` (audible playback actually began) |

Where to read it:

- **Console:** one `console.info('[music-perf]', …)` line per played track.
- **Logs app:** a `Music playback phases` info event via `core/logger.js`
  (`/api/logs/ingest`). The logger's default level is `warning`, so raise it
  (`localStorage.ethosLogLevel = 'info'`) to see these events in the Logs app.

Measurement only — it never changes playback behaviour, caching or the UI, and
adds no dependencies. A blocked autoplay (no user gesture yet) means `playing`
never fires and no line is logged for that attempt; a stream error logs the
phases collected so far with `–` for the missing ones.

## Troubleshooting / Maintenance

### Wyszukane utwory z YouTube nie grają (`Sign in to confirm you're not a bot`)

Objaw: kliknięcie wyniku w `/music` nic nie odtwarza, a w logu core (`/api/logs`,
`journalctl -u ethos-nas`) powtarza się `music stream resolve failed …` /
`ERROR: [youtube] <ID>: Sign in to confirm you're not a bot.` Przyczyna: przestarzały **yt-dlp**
albo **brak solvera EJS** w prywatnym venv pakietu `ethos-music-engine`. Od yt-dlp 2026.12+ sam
najnowszy yt-dlp nie wystarcza: silnik musi mieć wheel `yt-dlp-ejs`, dostępny Node
(`/usr/local/bin/node`) i klienty `web_music` → `web_embedded` (domyślne `tv_samsung`/`visionos`
zwracają `LOGIN_REQUIRED`). Core nie ma własnego yt-dlp ani auto-updatera (`requirements.txt` go nie
zawiera, Settings nie ma przycisku aktualizacji).

Diagnostyka:

```bash
curl -s http://127.0.0.1:8096/health      # wersja / yt_dlp zgłoszona przez silnik
journalctl -u ethos-nas --since '1 hour ago' | grep -E 'music stream resolve failed|Sign in to confirm'
grep -nE 'yt-dlp(-ejs)?==' ~/apps/compose/ethos-packages/ethos-music-engine/manifest.json \
                           ~/apps/compose/ethos-packages/ethos-download-engine/manifest.json
# „yt-dlp aktualny, a bot-check nadal” → sprawdź runtime/EJS (verbose silnika):
sudo -n /var/lib/ethos-nas/data/packages/apps/ethos-music-engine/venv/bin/yt-dlp -v \
  --skip-download 'https://www.youtube.com/watch?v=<ID>' 2>&1 | \
  grep -E 'JS runtimes|JS Challenge|challenge solver|player API|LOGIN_REQUIRED'
command -v node   # musi być /usr/local/bin/node (js_runtimes)
```

Naprawa (obie silniki aktualizujemy razem — muszą mieć **ten sam** pin yt-dlp, yt-dlp-ejs i hash
wheelhouse):

1. Sprawdź najnowszy wheel `yt_dlp-<ver>-py3-none-any.whl` i `yt_dlp_ejs-<ver>-py3-none-any.whl` na
   PyPI (URL + sha256) i przetestuj je w tymczasowym venv z Node (`--js-runtimes node`) oraz
   klientem `web_music` na wcześniej failującym video ID (np. przez `POST /resolve` silnika).
2. W `ethos-packages`: bump `version` + `changelog` w `ethos-music-engine` i `ethos-download-engine`,
   podmień `python.requirements` (`yt-dlp==<ver>`, `yt-dlp-ejs==<ver>`) oraz wpisy w
   `python.wheels[]` (URL, filename, sha256, `arch: "any"`); upewnij się, że silniki przekazują
   `js_runtimes` (Node) i `player_client` z `web_music`/`web_embedded`; szczegółowa procedura:
   `ethos-packages/AGENTS.md` → „yt-dlp pin”; guardy: `ethos-packages/tests/test_ytdlp_version_sync.py`
   i `ethos-*-engine/tests/test_youtube_ejs.py`.
3. `ethos-pack build`, `readme`, `lint`, `sign`, `verify`; testy repo (w tym
   `tests/test_ytdlp_version_sync.py`) i silników; commit + push na oba remoty.
4. Operator klika **Package Center → Update** (Music Engine i Download Engine). Agent nie instaluje
   pakietów na produkcji (update-only).
5. Po aktualizacji sprawdź `/health` na `:8096` i `:8103` — nowa wersja yt-dlp; powtórz nieudany utwór.

Uwaga: pojedyncze utwory nadal mogą wymagać cookies/loginu YouTube (np. treści z ograniczeniami
wiekowymi); wtedy sprawdź log silnika pakietu, nie tylko core.

### Niepobrane odcinki podcastów / zewnętrzne audio nie grają (CSP)

CSP strony PWA (`backend/main.py`, nagłówek `Content-Security-Policy`) ma
`media-src 'self' blob: http://localhost:* http://127.0.0.1:*` — przeglądarka **zablokuje** każde
`<audio src="https://…">` z zewnętrznego CDN. Dlatego:

- `playSrc()` w `frontend/static/music/api.js` opakowuje zewnętrzny `http(s)://` URL (enklouzy
  podcastów, shared audio; poza `is_live`) w same-origin proxy
  `/api/music/episode-audio?url=…` (token dokłada `withToken`) z SSRF guardem, Range i limitem
  rozmiaru;
- utwory z YouTube idą przez `/api/music/stream`, a pobrane pliki grają z `blob:` (OPFS).

Nie poszerzaj CSP o `https:` — to omija guardy proxy i osłabia stronę. Regresję pilnuje
`tests/test_music_play_src.py` (oraz `tests/test_music_pwa.py`); nowe źródło audio przepuszczaj
przez proxy albo `blob:`.

## Feature parity with the retired APK

| Android app | `/music` PWA |
|---|---|
| Home (greeting, recents, playlists) | same layout |
| Unified search (YouTube + podcasts + radio + library + playlists, suggestions, history, filters) | `type=all`, 300 ms debounce, local history (12) |
| Podcasts (catalog, subscribe, RSS, feed refresh, resume, offline episodes) | same endpoints, episodes cached in IDB |
| Radio (150 stations, categories, favourites, recents, HLS) | same catalog + `/radio/state` |
| Library (liked, playlists, shared playlists) | playlists only — likes live in the „Polubione” playlist
| Offline playlists (auto-download, delete when removed) | same (IndexedDB) |
| “Download whole playlist to the phone” | same button in the playlist view |
| Full player (seek, shuffle, repeat, like, queue, sleep timer) | same |
| Media Session / lock screen | same |
| Cast dialog, Bluetooth output picker | **not available** in a PWA |
| ICY “now playing” for live radio | **not available** (browser cannot read the stream headers) |
| Auto Backup restore after uninstall | **not available** — NAS state returns, device downloads do not |
| Self-hosted APK updates | obsolete: the page updates with the NAS |

## Files

| File | Role |
|---|---|
| `frontend/music.html` | standalone shell: login, nav, mini player, full player, sheet, toast host |
| `frontend/manifest-music.webmanifest` | install metadata + Search/Downloads shortcuts |
| `frontend/static/css/music.css` | phone layout on the shared tokens, both themes |
| `frontend/static/music/music.js` | auth, router, views, reachability/theme, sheets, player UI, NAS library, batch-to-NAS |
| `frontend/static/music/player.js` | `Engine`: queue (+reorder), rate, sleep (`end-of-track`), offline-only queue, Media Session, local-first source, HLS, history reporting |
| `frontend/static/music/offline.js` | IndexedDB store, download queue, pause/cancel, rate+ETA, priority, quota, key migration, local search |
| `frontend/static/music/api.js` | JSON helper, track keys, playback vs download URLs |
| `frontend/sw.js` | shell precache (page, CSS, module graph incl. core) + offline fallback |
| `backend/routers/music.py` | HTTP surface: search ranking, playlists/state, radio, podcasts, stream + media proxies |
| `backend/services/ytdlp_service.py` | engine package calls (search/resolve/download/version) + their caches |
| `backend/services/music_library.py` | music dir + per-user config, library listing (20 s cache), sidecar metadata |
| `backend/services/music_export.py` | playlist → ZIP (audio + `playlist.m3u8` + README), caps, temp-file lifecycle |
| `backend/routers/updates.py` | `RETIRED_APPS = {"music"}` → 404 for the old APK channel |
| `frontend/static/apps/settings.js` | APK list without Music, “Open /music” card |
| `scripts/make_icons.py` | `render_music()` → `music-192/512`, maskable, apple-touch |

## Tests

```bash
.venv/bin/python tests/test_music_pwa.py            # Playwright: 86 checks — login, search, downloads, gestures, NAS library, offline-first, export
.venv/bin/python tests/test_music_export_zip.py     # ZIP contract: naming, M3U8, caps, traversal, 200/404/409/401
.venv/bin/python tests/test_music_liked_playlist.py # like ↔ „Polubione” mirroring, legacy migration, playlist reorder
.venv/bin/python tests/test_music_episode_proxy.py  # SSRF guard, redirects, Range, size caps, cover proxy, retired APK
.venv/bin/python tests/qa_music_deep.py             # QA matrix A–N (incl. a 2 000-track playlist)
.venv/bin/python tests/test_pwa_assets.py           # manifest, icons, public paths, worker precache
.venv/bin/python tests/test_app_ui.py               # Settings contract (music-pwa-link, no apk-link-music)
.venv/bin/python tests/test_frontend_modules.py     # import graph + worker references
```

UI/UX and feature work: [`music-ux.md`](music-ux.md).

## Status

- [x] Public `/music` page, manifest, icons, SW precache + offline fallback
- [x] Login gate reusing the desktop token; install prompt; offline pill
- [x] Search (tracks/podcasts/radio/library/playlists), suggestions, history
- [x] Podcasts: catalog, subscriptions, feed refresh, episode download + resume
- [x] Radio: catalog, categories, favourites/recents, HLS, live badge
- [x] Library: playlists (likes are the „Polubione” playlist), shared playlists (read-only), create/delete
- [x] Device downloads: playlist mirroring, quota guard, storage meter, retries
- [x] Full player: Media Session, queue, shuffle/repeat, sleep timer, like
- [x] `episode-audio` proxy with SSRF guard and size cap
- [x] APK channel retired (endpoint 404, Settings row removed)
- [x] Context queues (tap a result → the whole list plays), queue edit/clear, back nav, deep links
- [x] Search paging + kept filters, radio recents, Media Session position scrubber
- [x] Downloads: pinned manuals survive a sync, in-flight cancel, cover after slot, delete wins races
- [x] Shared progress panel (`frontend/static/css/progress.css`) on `/music`
- [x] Resumable downloads — a cut stream or reload continues with
  `Range: bytes=<done>-` (partial chunks in IndexedDB)
- [x] Per-row progress (%, bytes, rate, ETA), sticky summary bar, no list rebuild
  while bytes stream in; the batch task reports bytes and ends `failed` with Retry
- [x] Per-row cancel (keeps the bytes) and pause/resume, both surviving a reload
- [x] Playlist mirroring is not “pinned”: “Pobierz na telefon” can still be undone
  by removing the track from the playlist
- [x] User storage cap, orphan sweep, LRU object URLs, stable row keys + migration
- [x] `/api/music/thumb` so downloaded tracks keep their cover offline
- [x] UI/UX: tablet rail, banner + reachability model, theme `auto`, skeletons,
  error/empty states, focus rings, 44 px targets, swipe gestures
- [x] Player: rate chip, sleep sheet (incl. „koniec utworu”), episode skip,
  queue reorder, mini-player seek
- [x] Offline-first: local search, downloads search/sort, „Tylko z urządzenia”,
  library/radio/podcast offline states
- [x] Features: play history, NAS library tab, „Pobierz na NAS” with progress,
  „Zapisz kolejkę jako playlistę”, „przesłuchane” badge
- [x] Podcast auto-download per subscription, playlist reorder (`PATCH …/order`)
- [x] `P2-04`: yt-dlp and library code extracted into services
- [x] Export to the phone: single track + playlist ZIP (`playlist.m3u8`, README, caps), Wi-Fi-only, per-playlist prefetch, playlist sizes
- [x] Playback: EQ + normalisation, rate per podcast (0,5–3×), sleep „po N utworach” z fade-out, A–B loop, „pomiń intro”
- [x] Playlists: rename, local search, M3U import (matched/unmatched report)
- [x] `share_target` (link from the OS) and the Diagnostyka screen
- [x] Podcast chapters (`podcast:chapters` + `/api/music/chapters`)
- [x] Library: artist grouping in the NAS tab, play counter + „Najczęściej grane”, podcast „keep last N played”
- [x] Docs, guards and CHANGELOG updated
- [x] Long lists render in chunks (`htmlList`): a 2 000-track playlist opened in 60 ms instead of
  800 ms, and only the first 120 rows exist until the user scrolls
- [ ] Optional: engine/yt-dlp update card in Settings; podcast chapter list
- [ ] Optional: deduplicate the phone UI and the desktop package UI

## Module layout (since 2.53.2)

`music.js` (~4 100 lines) was split 1:1 into focused ES modules — no behaviour
change, same `/api/music/*` surface. `music.js` stays the entry point loaded by
`music.html`; every module is in the service-worker precache list.

| Module | Responsibility |
|---|---|
| `music.js` | entry: boot only (auth check → `startApp` / offline boot) |
| `wire.js` | `wirePublicUi` (global listeners) + the `data-act` click dispatcher; handler maps are composed lazily (state.js ↔ wire.js cycle) |
| `nav.js` | view routing + renderer registry (`setRenderers`) |
| `state.js` | store, localStorage prefs, auth/session, `loadState`/`startApp` |
| `net.js` | reachability probes, banner, theme |
| `dom.js` | markup helpers (rows/cards/skeletons), sheets |
| `actions.js` | mutations: likes, exports, NAS batch downloads, episodes, share links |
| `menus.js` | row/download menus, playlist pickers |
| `player-ui.js` | mini/full player, queue, sleep timer, engine wiring |
| `playback.js` | queue context + play orchestration |
| `gestures.js` | swipes |
| `view-{home,search,library,downloads,podcasts,radio,settings}.js` | one view each; each exports its `handlers` for the dispatcher |

Dependency direction is one-way (views → actions/menus → state/dom); the only
cycle is `state.js ↔ wire.js`, safe because both sides only call each other at
runtime. Guard: `tests/test_music_pwa.py`, `tests/qa_music_deep.py`.
