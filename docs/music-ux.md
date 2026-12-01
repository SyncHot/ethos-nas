# Music PWA (`/music`) — UI/UX and feature expansion

Status: **shipped in v2.44.0** (see the checkboxes at the end).
Spec baseline: [`music-pwa.md`](music-pwa.md) · downloads plan:
[`music-downloads-progress.md`](music-downloads-progress.md).

Three phases, one release, **no new backend endpoints** — everything rides the
existing `/api/music/*` surface. Scope: the standalone phone/tablet page
(`frontend/music.html`, `static/music/{music,player,offline,api}.js`,
`static/css/music.css`). The desktop Music package is untouched.

## Why

The page worked but felt like a prototype: one 6-tab bottom bar stretched onto a
tablet, a mini player with a single button and a non-seekable progress line, no
gestures, and an offline mode you could only reach by remembering that
„Pobrane” exists. Meanwhile the NAS already had the endpoints for playback
history, the server-side music library and batch downloads — none of them were
reachable from the phone.

## What changed

### Shell, layout and design system

- **Context banner** under the top bar for `offline` / `nas-down`, with
  `Spróbuj ponownie` and `Pobrane`. The `#mu-net` pill keeps a single source of
  truth (`ui.net = online | nas-down | offline`).
- **Reachability model**: `navigator.onLine` for the link, a cheap
  `/api/system/status` probe (plain `fetch`, so a 401 cannot trigger the token
  reload) every 30 s when healthy, every 5 s after a failure, immediately on
  `online`/`visibilitychange`.
- **Theme**: `dark | light | auto` (`ethos.music.theme`), resolved through
  `prefers-color-scheme`; the shared `ethos-theme` key still stores only
  `dark`/`light`, so the desktop shell never sees `auto`.
- **Tablet ≥900 px**: navigation becomes a left rail (7 entries, `Pobrane`
  included), content is centred at ≤1080 px with 3–4 column grids, the mini
  player docks as a wide bar, the player turns into a centred dialog; ≥1200 px
  moves the player to a side panel. The phone keeps its 6-tab bottom bar.
- **Component layer**: `.mu-skeleton` rows (search, catalogues, library),
  `.mu-error` with retry, `emptyHtml(text, actions)` with CTAs, `:focus-visible`
  rings, 44 px minimum hit areas, safe-area insets, `prefers-reduced-motion`
  respected by skeletons and bars.

### Player & mini player

- Mini player: `⏮ / ⏯ / ⏭`, a **seekable** bar (same 0..1000 scale as the full
  player, `aria-valuetext`), swipe **up** to expand.
- Full player: swipe **down** to close (60 px threshold, opacity feedback,
  vertical only so mobile OS edge gestures keep working), `Escape` closes it.
- **Rate chip** 0.75/1/1.25/1.5/2 persisted per kind (`ethos.music.rate`:
  tracks 1.0, episodes 1.25), applied on every track change and saved in the
  session.
- **Sleep timer sheet**: 15/30/45/60/90 min, „koniec utworu”, custom 5–120 min,
  „Wyłącz”.
- **Podcast skip** `−15 s` / `+30 s` (episodes only), queue badge with the item
  count, queue reorder (↑/↓), „Oznacz jako przesłuchane” + a `przesłuchane`
  badge (resume position ≈ duration).

### Offline-first

- **Local search** (`offline.searchLocal`): case/diacritic-insensitive tokens
  over downloaded rows; always shown as „Na tym urządzeniu”, and the only
  section when the NAS is unreachable. A failed server search falls back to the
  local results instead of a dead end.
- **„Pobrane”**: search field, sort (`Najnowsze | A–Z | Rozmiar`), existing
  filters, and a **„Tylko z urządzenia”** switch that puts the engine in
  `offlineOnly` mode — the queue skips tracks that are not on the device and
  reports the count once.
- **Biblioteka**: `Ostatnia synchronizacja HH:MM` + `Odśwież`; shared playlists
  say they need a connection instead of rendering an empty card.
- **Radio / podcasty**: radio explains it is live-only without the NAS (favourites
  are listed, disabled); podcasts list downloaded episodes and stop pretending a
  catalogue refresh is possible.
- **Background work**: probes pause in a hidden tab; downloads keep their own
  pause/retry semantics from `music-downloads-progress.md`.

### Features

- **Playback history**: `POST /api/music/history` once per track per 30 min
  (skipped offline); the UI mirrors the entry locally, so „Ostatnio odtwarzane”
  on Home updates without a reload.
- **NAS library**: `Biblioteka → Na serwerze` lists `GET /api/music/library`
  (200-per-page, client-side filter), plays through `library-file` and offers the
  usual row menu („Pobierz na to urządzenie” included).
- **„Pobierz na NAS”** in a playlist: `POST /api/music/download-batch` with the
  YouTube ids (max 100, invalid skipped), then polls
  `GET /api/music/downloads/progress` into a `core/progress` task that ends
  `done`/`failed`; a 502 (engine missing) explains where to install it.
- **„Zapisz kolejkę jako playlistę”**: create + one `PUT …/tracks` per item.

## Files

| File | Change |
|---|---|
| `frontend/music.html` | banner, mini transport + seek, rate/skip chips, queue badge + save, `Pobrane` rail entry, menu (theme/about) |
| `frontend/static/music/music.js` | reachability, theme, skeletons/errors, search filters + local section, downloads search/sort/offlineOnly, library tabs + NAS list, radio/podcast offline states, history mirror, rate/sleep/skip/gestures, batch-to-NAS, queue save, podcast auto-download, playlist reorder |
| `frontend/static/music/player.js` | `setRate`, `sleepMode` (`end-of-track`), `moveAt`, `offlineOnly` + `skip-missing`, history throttle + `played` event, rate in the saved session |
| `frontend/static/music/offline.js` | `searchLocal()`, `stats()` |
| `frontend/static/css/music.css` | component layer (skeleton/error/tabs/inline search), mini seek + transport, player chips, queue badge, tablet rail + dialog player, a11y/touch/`prefers-reduced-motion` |
| `backend/routers/music.py` | `PATCH /api/music/playlists/{pid}/order` + the HTTP surface; engine/library code delegated to services |
| `backend/services/ytdlp_service.py`, `services/music_library.py` | P2-04 split: engine calls + caches / music dir, config, listing |
| `tests/test_music_pwa.py` | 31 new checks (see below) |

## Tests

`.venv/bin/python tests/test_music_pwa.py` — 74 checks, including the new ones:
tablet rail vs phone bottom bar, no horizontal scroll, 44 px targets; swipe
up/down; rate chip → `audio.playbackRate` + `ethos.music.rate`; sleep
„end-of-track” does not advance; one `POST /history` per track; NAS library tab
lists and plays through `library-file`; „Pobierz na NAS” sends ids and ends as a
finished task; queue → playlist creates the name and its tracks; a failed search
shows an error card and the retry re-runs it; offline search finds downloaded
tracks; `offlineOnly` skips a missing track with a single notice; a track moves
up through `PATCH …/order` and the repaint follows; enabling podcast
auto-download queues and finishes the newest episode.

Guards: `tests/test_pwa_assets.py`, `tests/test_frontend_modules.py`,
`tests/test_notification_ui.py`, `script/check_boundaries.py`,
`script/check_core_deps.py`, `ruff`.

## Out of scope

Lyrics, „similar tracks” autoplay, crossfade/gapless, equalizer, new backend
endpoints (hence no drag-and-drop playlist reorder), `share_target` in the
manifest, i18n (copy stays Polish).

## Status

- [x] Reachability model + banner + probe scheduling
- [x] Theme `auto` with system listener, shared key kept `light|dark`
- [x] Tablet rail, centred content, dialog/side-panel player
- [x] Skeletons, error cards with retry, empty states with CTAs
- [x] Focus rings, 44 px targets, safe-area, reduced motion
- [x] Mini player transport + seekable bar + swipe up
- [x] Player swipe-down close, `Escape`, sleep sheet, rate chip, episode skip
- [x] Queue reorder, queue count badge, „zapisz kolejkę jako playlistę”
- [x] Local search, „Na tym urządzeniu”, offline fallback for a failed search
- [x] Downloads: search, sort, „Tylko z urządzenia”
- [x] Library: sync line, refresh, offline shared-playlist notice, NAS tab
- [x] Radio/podcasts offline states
- [x] History reporting + local mirror
- [x] `Pobierz na NAS` with progress, engine-missing hint
- [x] Episode „przesłuchane” badge + action
- [x] Podcast auto-download per subscription (`ethos.music.podcastAuto`)
- [x] Playlist reorder (row menu ↑/↓ → `PATCH …/order`)
- [x] Tests, `music-pwa.md`, CHANGELOG, release v2.44.0 (UI/UX) and v2.45.0 (auto-download, reorder, P2-04)
