# Parity matrix — Android ⇄ web (F-13)

Single map of which feature lives on which EthOS surface, and the API endpoints
each surface consumes. AGENTS.md requires **feature parity**: every user-facing
feature of a phone client must exist in its web counterpart (and vice versa).
This document is **enforced by CI** — `scripts/check_parity_matrix.py` builds
the endpoint inventory from the live FastAPI app (`app.openapi()`) and fails on:

- an endpoint inside a parity domain that is not registered here (new feature
  without matrix update),
- a backtick path registered here that no longer exists (stale entry),
- a missing surface section.

When you add/rename/remove an endpoint in a parity domain, update the
**Registered API inventory** below in the same commit. Run locally:

```bash
.venv/bin/python scripts/check_parity_matrix.py
```

Parity domains (enforced): `/api/app`, `/api/gallery`, `/api/moments`,
`/api/music`, `/api/sync`, `/api/videos`. Domains outside this list (admin,
system, file management) are documented only where a phone client or PWA
consumes them and are not drift-enforced.

## Surfaces

| Surface | Kind | Counterpart | Parity domains / API |
|---|---|---|---|
| ethos-moments | Android APK (photo backup) | Photos app (`frontend/static/apps/gallery.js`) + Files upload | /api/sync, /api/gallery, /api/moments, /api/files (raw/stat/upload), /api/auth, /api/app |
| ethos-video | Android APK (video player) | `/videos` PWA + Video Station web app | /api/videos, /api/files/raw, /api/logs/client, /api/auth |
| /notes | Core PWA (`/notes`) | Desktop Sticky Notes package | package proxy (`/api/packages/ethos-sticky-notes/proxy/api/sticky-notes/…`), /api/auth |
| /videos | Core PWA (`/videos`) | Video Station web app + ethos-video APK | /api/videos |
| /music | Core PWA (`/music`) | Desktop Music app (APK retired — never resurrect) | /api/music |

## Photos — ethos-moments (Android) ⇄ Photos web app

The Moments APK is a **backup/sync client**: it copies the phone camera roll to
the NAS over the sync protocol; browsing happens in the web Photos app.

| Feature area | Android (ethos-moments) | Web counterpart | Endpoints |
|---|---|---|---|
| Server config + PAM login | ✓ (onboarding, connection test) | ✓ (Files/Photos use session auth) | `/api/auth/login` |
| Photo sync protocol (upload/mkdir/rename/rename/delete/list/stat) | ✓ (SyncWorker, conditions SSID/WiFi, foreground service) | server side; Files app shows results | `/api/sync/upload`, `/api/sync/mkdir`, `/api/sync/rename`, `/api/sync/delete`, `/api/sync/list`, `/api/sync/stat` |
| Raw file access for synced photos | ✓ | ✓ (Files raw download) | `/api/files/raw`, `/api/files/stat`, `/api/files/upload` |
| Photo browsing, timeline, calendar, map, faces, tags, albums | n/a (backup client) | ✓ Photos app | /api/gallery domain (inventory below) |
| Highlights / memories | n/a | ✓ | /api/moments domain (inventory below) |
| Self-update channel | ✓ (Forgejo releases + version check) | ✓ Settings → Update | `/api/app/version` |

## Video — ethos-video (Android) ⇄ /videos PWA + Video Station

| Feature area | Android (ethos-video) | Web counterpart (/videos PWA, Video Station) | Endpoints |
|---|---|---|---|
| Library / home / browse | ✓ | ✓ | `/api/videos/home`, `/api/videos/library`, `/api/videos/browse`, `/api/videos/list` |
| Playback (direct + HLS), transcoding | ✓ | ✓ (hls.js) | `/api/videos/stream`, `/api/videos/transcode`, `/api/videos/hls`, `/api/videos/info`, `/api/videos/status` |
| Subtitles (fetch/search/serve) | ✓ | ✓ | `/api/videos/subtitles`, `/api/videos/subtitles/fetch`, `/api/videos/subtitles/search` |
| Thumbnails + TMDB metadata/images | ✓ | ✓ | `/api/videos/thumbnail`, `/api/videos/tmdb/image`, `/api/videos/metadata/image` |
| Resume position | ✓ | ✓ (5 s flush, offline queue) | `/api/videos/resume`, `/api/videos/resume/all` |
| Offline export to phone storage | ✓ | ✓ (export sheet + download) | `/api/videos/exports`, `/api/videos/download-settings` |
| Config | ✓ | ✓ | `/api/videos/config` |
| Self-update channel | ✓ | ✓ | `/api/app/version`, `/api/app/download` |

## Notes — /notes PWA ⇄ Sticky Notes package

The notes PWA has **no Android APK**; its counterpart is the desktop Sticky
Notes native package. All note data goes through the package proxy (the package
owns its API and venv — core never imports it):

- `/api/packages/ethos-sticky-notes/proxy/api/sticky-notes/…` (CRUD, reminders)
- `/api/auth/login` for the PWA sign-in card
- Reminders arrive via Web Push through the shared service worker
  (`frontend/sw.js` owns `push` / `notificationclick`).

## Music — /music PWA ⇄ desktop Music app

The Music APK is **retired** (AGENTS.md: never resurrect; `/api/app/version?app=music`
answers 404). The phone client *is* the `/music` PWA; parity means the desktop
Music app and the PWA share the same `/api/music` domain (inventory below).

## Registered API inventory

Generated from `app.openapi()` — every endpoint of a parity domain must appear
here as an exact backtick path. **CI fails on drift in either direction.**

### /api/app

- `/api/app/version` — GET
- `/api/app/download` — GET

### /api/gallery

- `/api/gallery/albums` — GET,POST
- `/api/gallery/albums/{album_id}` — DELETE
- `/api/gallery/albums/{album_id}/add` — POST
- `/api/gallery/albums/{album_id}/remove` — POST
- `/api/gallery/browse` — GET
- `/api/gallery/calendar` — GET
- `/api/gallery/cameras` — GET
- `/api/gallery/config` — GET,POST
- `/api/gallery/faces` — GET
- `/api/gallery/faces/name` — POST
- `/api/gallery/favorite` — POST
- `/api/gallery/geo` — GET
- `/api/gallery/items` — GET
- `/api/gallery/meta` — GET
- `/api/gallery/ml/scan` — POST
- `/api/gallery/ml/status` — GET
- `/api/gallery/months` — GET
- `/api/gallery/mounts` — GET
- `/api/gallery/private` — POST
- `/api/gallery/private-download` — GET
- `/api/gallery/private-media` — GET
- `/api/gallery/private-pin` — POST
- `/api/gallery/private-pin/status` — GET
- `/api/gallery/private-pin/verify` — POST
- `/api/gallery/private-thumb` — GET
- `/api/gallery/rescan` — POST
- `/api/gallery/rescan-status` — GET
- `/api/gallery/scan` — GET
- `/api/gallery/sharpness-scan` — POST
- `/api/gallery/tags` — GET
- `/api/gallery/trash` — POST
- `/api/gallery/import` — POST
- `/api/gallery/auto-albums` — GET
- `/api/gallery/auto-albums/refresh` — POST
- `/api/gallery/auto-albums/reject` — POST

Parity decision: the whole `/api/gallery` domain is Photos-app (web) only —
the ethos-moments APK is a backup client (n/a), so `ml/scan` + `ml/status`
(#405) and every other gallery endpoint follow the same rule.

### /api/moments

- `/api/moments/highlights` — GET
- `/api/moments/item/{path}` — GET
- `/api/moments/library` — GET
- `/api/moments/month` — GET
- `/api/moments/stats` — GET
- `/api/moments/timeline` — GET

### /api/music

- `/api/music/chapters` — GET
- `/api/music/config` — GET,POST
- `/api/music/device-state` — POST
- `/api/music/download` — POST
- `/api/music/download-batch` — POST
- `/api/music/downloads/progress` — GET
- `/api/music/episode-audio` — GET
- `/api/music/export/zip` — GET
- `/api/music/history` — POST
- `/api/music/library` — GET
- `/api/music/library-file` — GET
- `/api/music/library/optimize` — GET,POST
- `/api/music/library/{name}` — DELETE
- `/api/music/liked` — DELETE,POST
- `/api/music/playlists` — POST
- `/api/music/playlists/shared` — GET
- `/api/music/playlists/{pid}` — DELETE,PATCH
- `/api/music/playlists/{pid}/import-m3u` — POST
- `/api/music/playlists/{pid}/order` — PATCH
- `/api/music/playlists/{pid}/tracks` — DELETE,PUT
- `/api/music/podcast-feed` — GET
- `/api/music/podcasts/catalog` — GET
- `/api/music/podcasts/subscribe` — POST
- `/api/music/podcasts/{pid}` — DELETE
- `/api/music/podcasts/{pid}/episodes` — PUT
- `/api/music/radio/state` — GET,PUT
- `/api/music/radio/stations` — GET
- `/api/music/resolve` — GET
- `/api/music/search` — GET
- `/api/music/search/suggest` — GET
- `/api/music/state` — GET,PUT
- `/api/music/stream` — GET
- `/api/music/thumb` — GET
- `/api/music/replaygain/scan` — POST
- `/api/music/replaygain/status` — GET

### /api/sync

- `/api/sync/delete` — DELETE
- `/api/sync/list` — GET
- `/api/sync/mkdir` — POST
- `/api/sync/rename` — POST
- `/api/sync/stat` — GET
- `/api/sync/upload` — POST
- `/api/sync/client/jobs` — POST
- `/api/sync/client/pair` — POST
- `/api/sync/client/pairing` — GET
- `/api/sync/client/pairing/rotate` — POST
- `/api/sync/client/pause` — POST
- `/api/sync/client/selective` — POST
- `/api/sync/client/selective/{job_id}` — GET
- `/api/sync/client/status` — GET

### /api/videos

- `/api/videos/bootstrap` — GET
- `/api/videos/browse` — GET
- `/api/videos/config` — GET,POST
- `/api/videos/download-settings` — GET,POST
- `/api/videos/exports` — GET,POST
- `/api/videos/exports/{job_id}` — DELETE,GET
- `/api/videos/exports/{job_id}/consumed` — POST
- `/api/videos/exports/{job_id}/download` — GET
- `/api/videos/hls` — POST
- `/api/videos/hls/{sid}/index.m3u8` — GET
- `/api/videos/hls/{sid}/stop` — DELETE,POST
- `/api/videos/hls/{sid}/{name}` — GET
- `/api/videos/home` — GET
- `/api/videos/info` — GET
- `/api/videos/library` — GET
- `/api/videos/list` — DELETE,GET,POST
- `/api/videos/metadata/image` — GET
- `/api/videos/metadata/refresh` — POST
- `/api/videos/metadata/status` — GET
- `/api/videos/metadata/test` — GET
- `/api/videos/resume` — DELETE,GET,POST
- `/api/videos/resume/all` — GET
- `/api/videos/status` — GET
- `/api/videos/stream` — GET
- `/api/videos/subtitles` — GET
- `/api/videos/subtitles/fetch` — POST
- `/api/videos/subtitles/offset` — GET,POST
- `/api/videos/subtitles/search` — GET
- `/api/videos/thumbnail` — GET
- `/api/videos/tmdb/image` — GET
- `/api/videos/tmdb/refresh` — POST
- `/api/videos/tmdb/status` — GET
- `/api/videos/tmdb/test` — GET
- `/api/videos/transcode` — GET

## Commercial NAS parity audit

A separate axis of "parity" — ethos-nas vs Synology DSM / QNAP QTS / TerraMaster TOS — is
documented in [`docs/audit/2026-12-23-parity-synology-qnap-terramaster.md`](audit/2026-12-23-parity-synology-qnap-terramaster.md)
(ticket #351). Hard gaps found there are tracked as feature tickets (#354 iSCSI, #355 NFS);
this matrix stays the Android ⇄ web map and is not changed by that audit.

## Maintenance rules

1. New endpoint in a parity domain → add it to the inventory **and** to the
   feature table of the affected surface(s) in the same commit.
2. Renamed/removed endpoint → update or delete its inventory line.
3. New phone/PWA surface → add a Surfaces row + a feature section, and extend
   `REQUIRED_SURFACES` / `PARITY_DOMAINS` in `scripts/check_parity_matrix.py`.
4. Missing features are **per-feature tickets** — this matrix documents parity,
   it does not implement it (scope-out of #150).
