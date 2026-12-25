# Environment variables — EthOS NAS

Every `ETHOS_*` variable the backend reads is resolved **once**, in
[`backend/config.py`](../backend/config.py) (the `settings` singleton). No other
module reads environment variables directly.

## How values are loaded

Precedence (highest wins):

1. **Real environment** — e.g. systemd `Environment=` / `EnvironmentFile=`.
   The production unit loads `/etc/ethos-nas/ethos.env` (root-owned, mode 0600)
   via `EnvironmentFile=-/etc/ethos-nas/ethos.env`.
2. **`<repo>/.env`** — `KEY=*** lines (mode 0600) loaded at import time;
   never overrides a value already present in the real environment.

Numeric settings are validated: a bad value (garbage, empty string, out-of-range)
logs a WARNING and falls back to the documented default instead of crashing or
misbehaving silently.

> Setup-script variables (`ETHOS_SHARES`, `ETHOS_INSTALL_DOCKER`,
> `ETHOS_SKIP_DOCKER`, `ETHOS_GRANT_HOME_ACL`) are read by
> `setup_scripts/setup_service.sh`, not by the backend — see
> [ops.md §2](ops.md#2-first-installation).

## Server core

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_HOST` | `0.0.0.0` | Bind address for the HTTP server. |
| `ETHOS_PORT` | `9000` (1–65535) | Listen port. |
| `ETHOS_DEBUG` | `false` | Development mode; skips the JWT-secret bootstrap enforcement. |
| `ETHOS_ALLOW_INSECURE` | `false` | Explicit opt-in to run with the built-in placeholder JWT secret (throwaway boxes only). |
| `ETHOS_CORS_ORIGINS` | `http://localhost,http://127.0.0.1` | Comma-separated list of allowed CORS origins. |
| `ETHOS_JWT_SECRET` | auto-generated | JWT signing secret. Precedence: real env → `.env` → persisted `<DATA_DIR>/jwt_secret` (generated once, 0600) → generated. Required in production; the repo placeholder makes every token forgeable. |
| `ETHOS_FFMPEG_LOGLEVEL` | `error` | FFmpeg `-loglevel` for remux/thumbnail jobs. Keep `error` in production; `info` while debugging media pipelines. |
| `ETHOS_DATA_DIR` | `<repo>/backend/data` | Directory for JSON state stores, caches, trash. Overridable so a second instance runs fully isolated. |
| `ETHOS_TRASH_VOLUME_LOCAL` | `true` | Recycle bin on the item's own filesystem (`<mount>/.@Recycle/<user>`, instant rename) instead of copying into `<DATA_DIR>/trash`. Set `0` to keep everything under `DATA_DIR`. |

## First-run setup and Linux accounts

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_SETUP_STATE` | `/etc/ethos-nas/setup.json` | First-boot claim state written by `ethos-firstboot`; while it exists without `claimed_at` the UI offers the setup wizard. |
| `ETHOS_SET_PASSWORD_HELPER` | `/usr/local/bin/ethos-set-password` | Root-owned helper for the password database (chpasswd). An overridden path (tests) runs directly, without sudo. |
| `ETHOS_USER_ACCOUNTS_HELPER` | `/usr/local/bin/ethos-user-accounts` | Root-owned helper for the Linux account lifecycle. Same contract as above. |
| `ETHOS_RCLONE_CONFIG` | *(empty)* | Path to an rclone config for offsite backup replication. Credentials stay in rclone's own config; the API never reads or returns them. |

## Packages (Package Center)

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_PACKAGES_ALLOW_INSECURE` | `false` | Test-only: allow `http://127.0.0.1` repositories in isolated tests. Never enable on a real NAS. |
| `ETHOS_PACKAGES_ALLOW_PRIVATE` | `false` | Allow catalog fetches from private/loopback addresses (LAN repos). |
| `ETHOS_PACKAGES_MAX_INDEX_BYTES` | 5 MiB | Cap on a downloaded package index. |
| `ETHOS_PACKAGES_MAX_MANIFEST_BYTES` | 2 MiB | Cap on a package manifest. |
| `ETHOS_PACKAGES_MAX_ARTIFACT_BYTES` | 256 MiB | Cap on a package artifact download. |
| `ETHOS_PACKAGES_TTL_SECONDS` | 900 (≥1) | Cache TTL for catalog fetches. |
| `ETHOS_PACKAGES_MIN_FREE_MB` | 2048 | Refuse install/update when the data filesystem has less free space. |
| `ETHOS_PACKAGES_DOCKER_ROOT` | *(empty)* | Docker Root Dir from `docker info`; auto-detected when empty (both this and the data reserve are checked). |
| `ETHOS_PACKAGE_PULL_TIMEOUT` | 900 s (≥60) | Budget for `docker compose pull` (separate from the shared compose timeout). |
| `ETHOS_PACKAGES_UPDATE_CHECK` | `true` | Background check for package updates. |
| `ETHOS_PACKAGES_UPDATE_CHECK_HOURS` | 6.0 (≥0.1) | Cadence of the update check. |
| `ETHOS_PACKAGES_HEALTH_CHECK` | `true` | Container-health monitor. |
| `ETHOS_PACKAGES_HEALTH_INTERVAL_SECONDS` | 90 (≥1) | Health-check interval. |
| `ETHOS_PACKAGES_DEFAULT_SOURCE` | `true` | Seed the official signed source on a fresh install (tests set `0`). |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_NAME` | `EthOS Community Packages` | Display name of the seeded source. |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_URL` | `https://raw.githubusercontent.com/SyncHot/ethos-packages/main/index.json` | Index URL of the seeded source. |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_KEY` | built-in Ed25519 release pubkey | Signing key pinned for the seeded source. |

## Core updates (Settings → Update)

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_UPDATE_ENABLED` | `true` | Enable the signed core-update check. |
| `ETHOS_UPDATE_INDEX_URL` | `https://raw.githubusercontent.com/SyncHot/ethos-nas/master/releases/index.json` | Signed release index URL (check path only — nothing is installed from here). |
| `ETHOS_UPDATE_PUBKEY` | built-in Ed25519 release pubkey | Public half of the offline release key; verifies the index. |
| `ETHOS_UPDATE_HELPER` | `/usr/local/bin/ethos-update` | Root helper that applies an update (argument-free sudo). An overridden path (tests) runs directly. |
| `ETHOS_UPDATE_MAX_INDEX_BYTES` | 256 KiB | Cap on the release index download. |
| `ETHOS_UPDATE_TTL_SECONDS` | 3600 (≥1) | Cached result served without a network round-trip. |
| `ETHOS_UPDATE_CHECK_HOURS` | 24.0 (≥0.1) | Background check cadence. |
| `ETHOS_EXTENSION_DOWNLOAD_URL` | GitHub latest-release zip | Browser-extension fallback link for Settings → Updates. |

## OS package updates (apt)

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_OS_UPDATE_ENABLED` | `true` | Enable Ubuntu apt upgrades of the current release only. |
| `ETHOS_OS_UPDATE_HELPER` | `/usr/local/bin/ethos-os-update` | Root helper (`check|apply`, no other arguments). Overridden path (tests) runs directly. |
| `ETHOS_OS_UPDATE_TTL_SECONDS` | 3600 (≥1) | Cache TTL for check results. |
| `ETHOS_OS_UPDATE_CHECK_HOURS` | 24.0 (≥0.1) | Background check cadence. |
| `ETHOS_OS_UPDATE_CHECK_TIMEOUT` | 180 s (≥1) | Timeout for one check run. |

## OS image (A/B) updates

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_OS_IMAGE_ENABLED` | `true` | Enable signed A/B rootfs image updates. |
| `ETHOS_OS_IMAGE_INDEX_URL` | `https://raw.githubusercontent.com/SyncHot/ethos-os-release/main/releases/index.json` | Signed ethos-os-release index URL. |
| `ETHOS_OS_IMAGE_PUBKEY` | built-in Ed25519 release pubkey | Verifies the image index/artifacts. |
| `ETHOS_OS_IMAGE_HELPER` | `/usr/local/bin/ethos-os-image` | Root helper that writes the standby slot. Overridden path (tests) runs directly. |
| `ETHOS_OS_IMAGE_TTL_SECONDS` | 3600 (≥1) | Cache TTL for check results. |
| `ETHOS_OS_IMAGE_CHECK_HOURS` | 24.0 (≥0.1) | Background check cadence. |
| `ETHOS_OS_IMAGE_MAX_BYTES` | 4 GiB | Cap on the image artifact download. |

## System health monitor

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_HEALTH_CHECK_INTERVAL` | 300 s (≥1) | How often the background checker runs. |
| `ETHOS_DISK_WARN_PERCENT` | 90.0 (0–100) | Warn when any real mount's usage reaches this percent. |
| `ETHOS_DISK_RECOVER_PERCENT` | 85.0 (0–100) | Clear the disk alert below this percent (hysteresis). |
| `ETHOS_HEALTH_ALERT_COOLDOWN` | 21600 s (≥1) | Re-alert at most once per window while a condition persists. |
| `ETHOS_MEMORY_WARN_PERCENT` | 90.0 (0–100) | RAM usage warning threshold. |
| `ETHOS_MEMORY_RECOVER_PERCENT` | 85.0 (0–100) | RAM recovery threshold. |
| `ETHOS_TEMP_WARN_CELSIUS` | 85.0 | Temperature warning threshold (°C); recovery is fixed at warn − 5 °C. |
| `ETHOS_SWAP_WARN_PERCENT` | 50.0 (0–100) | Swap usage warning threshold. |
| `ETHOS_SWAP_RECOVER_PERCENT` | 40.0 (0–100) | Swap recovery threshold. |

## Memory-pressure guard

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_PRESSURE_CHECK_INTERVAL` | 15.0 s (≥0.1) | PSI sampler interval. |
| `ETHOS_PRESSURE_FILE` | `/proc/pressure/memory` | PSI source; tests point this at a fixture file. |
| `ETHOS_PRESSURE_SOFT_AVAILABLE_PCT` | 8.0 (0–100) | Soft pressure: log only. |
| `ETHOS_PRESSURE_HARD_AVAILABLE_PCT` | 4.0 (0–100) | Hard pressure: heavy work refuses to start until it clears. |
| `ETHOS_PRESSURE_SOFT_PSI_SOME` | 25.0 (0–100) | Soft PSI-some threshold. |
| `ETHOS_PRESSURE_HARD_PSI_FULL` | 10.0 (0–100) | Hard PSI-full threshold. |
| `ETHOS_PRESSURE_WAIT_SECONDS` | 300 s (≥1) | How long a queued render may wait for pressure to clear before failing. |

## Child process limits (media)

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_RENDER_MEM_LIMIT_MB` | 3072 | RLIMIT_AS for spawned render processes; `0` disables. |
| `ETHOS_PROBE_MEM_LIMIT_MB` | 1024 | RLIMIT_AS for probe processes. |
| `ETHOS_THUMB_MEM_LIMIT_MB` | 512 | RLIMIT_AS for thumbnail processes. |
| `ETHOS_CHILD_NICE` | 10 | Nice level for background media work (`0` = do not renice). |

## Network

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_NET_STATS_INTERVAL` | 60 s (≥1) | Throughput-history sampler interval. |
| `ETHOS_NETWORK_HELPER` | `/usr/local/bin/ethos-network` | Root helper for LAN/Wi-Fi selection (JSON on stdin, passwords never in argv). Overridden path (tests) runs directly. |
| `ETHOS_NETWORK_HELPER_TIMEOUT` | 100 s (≥5) | Timeout for one helper call. |
| `ETHOS_NETWORK_SCAN_CACHE_SECONDS` | 10 s (≥0) | Wi-Fi scan cache TTL. |

## Downloads

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_TB7_BASE` | `https://tb7.pl` | tb7.pl multihoster base URL; override only for tests/development. |

## Android APK and browser-extension delivery

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_MOMENTS_APK_PATH` | *(empty)* | Explicit Moments APK override (file). |
| `ETHOS_MUSIC_APK_PATH` | *(empty)* | Explicit Music APK override (file). |
| `ETHOS_VIDEO_APK_PATH` | *(empty)* | Explicit Video APK override (file). |
| `ETHOS_EXTENSION_ZIP_PATH` | *(empty)* | Explicit browser-extension zip/dir override; wins over the deployed and dev-checkout locations. |

## System integration

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_SERVICE_UNIT` | `ethos-nas.service` | The systemd unit that runs EthOS (self-management router). |
| `ETHOS_TMUX_SOCKET` | `/run/ethos-terminal/tmux.sock` | Socket of the dedicated tmux server that outlives ethos-nas restarts; falls back to tmux's default socket when the unit is not installed. |

## Retention and cleanup

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_RETENTION_INTERVAL` | 21600 s | How often the retention sweep runs. |
| `ETHOS_TEMP_CHUNK_TTL_HOURS` | 24 (≥1) | Abandoned chunked uploads and playback transcodes older than this are removed. |
| `ETHOS_TRASH_RETENTION_DAYS` | 30 (≥1) | File Manager recycle bin retention. |
| `ETHOS_PART_FILE_MAX_AGE_HOURS` | 24 (≥1) | Orphan `*.part` files older than this are reaped. |
| `ETHOS_PART_SWEEP_ROOTS` | `/home,/mnt,/media` | Roots swept for orphan `*.part` files; an empty list disables the reap. |
| `ETHOS_DISK_CLEAN_SUGGESTION_BUDGET` | 20.0 s (≥1) | Wall-clock budget for one Disk Cleaner suggestion sweep. |

## Uploads and thumbnails

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_UPLOAD_MIN_FREE_MB` | 512 | Refuse uploads that would drop the target filesystem below this floor. |
| `ETHOS_THUMB_CACHE_MAX_FILES` | 20000 | LRU cap for the image thumbnail cache. |
| `ETHOS_VIDEO_THUMB_CACHE_MAX_FILES` | 5000 | LRU cap for the video thumbnail cache. |
| `ETHOS_VIDEO_THUMB_CONCURRENCY` | 2 | Concurrent video thumbnail workers. |

## Subtitle search (OpenSubtitles)

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_SUBTITLE_API_KEY` | *(empty)* | OpenSubtitles.com API v1 key. **Required for subtitle search/fetch** — without it both endpoints answer 503 (`Subtitle provider is not configured`). Read only in `config.py`; never logged, never returned by any endpoint. See below. |
| `ETHOS_SUBTITLE_LANGUAGE` | `en` | Language preference passed to the provider as-is (e.g. `pl`, `en`). |
| `ETHOS_SUBTITLE_CACHE_MAX_FILES` | 200 (≥1) | Cap on cached fetched subtitles under `<DATA_DIR>/subtitles/`. |

### Configuring subtitle search

Subtitle search uses the **OpenSubtitles.com REST API v5/v1**
(`https://api.opensubtitles.com/api/v1`; the XML-RPC endpoint is deprecated).
The API key is free for personal use:

1. Create an account at [opensubtitles.com](https://www.opensubtitles.com) and
   request/generate an API key from your account (API consumers section).
2. Put the key where the service loads it — production: `/etc/ethos-nas/ethos.env`
   (root-owned, mode 0600):

   ```bash
   sudo sh -c 'echo "ETHOS_SUBTITLE_API_KEY=***" >> /etc/ethos-nas/ethos.env'
   sudo chmod 600 /etc/ethos-nas/ethos.env
   ```

   Development checkout: the same line in `<repo>/.env` (mode 0600). A real
   environment variable always wins over both.
3. Optionally set `ETHOS_SUBTITLE_LANGUAGE=pl` (default `en`).
4. Restart the service (Settings → Restart, or `sudo systemctl restart ethos-nas`).

Without a key everything else keeps working: sibling `.srt`/`.vtt` subtitles
found next to the video are listed as before; only the online search/fetch
endpoints return 503 with a human-readable detail.

## Unified log store

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_LOG_RING_SIZE` | 5000 | In-memory ring size (entries). |
| `ETHOS_LOG_MAX_BYTES` | 1 MiB | Per-file size cap for `<DATA_DIR>/logs/events.jsonl`. |
| `ETHOS_LOG_FILES` | 5 | Rotated generations kept. |
| `ETHOS_LOG_DEDUPE_WINDOW` | 30.0 s (≥0.1) | Identical events inside this window fold into one row with `count`. |
| `ETHOS_LOG_INGEST_PER_MIN` | 120 (≥1) | Browser/package ingest budget per user (events per minute). |
| `ETHOS_LOG_LEVEL` | `info` | Base level for the Python loggers (`debug|info|warning|error`). |

## State snapshots

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_CONFIG_SNAPSHOT` | `1` | Daily archive of every JSON store + gallery index in `<DATA_DIR>/snapshots/`; set `0`/`false` to disable. |
| `ETHOS_CONFIG_SNAPSHOT_INTERVAL` | 86400 s (≥1) | Snapshot interval. |
| `ETHOS_CONFIG_SNAPSHOT_KEEP` | 7 | Snapshots kept. |

## UPS / NUT status

| Variable | Default | Purpose |
|---|---|---|
| `ETHOS_UPSC_BIN` | `upsc` | Path to the NUT client binary probed read-only by `GET /api/system/ups`. EthOS never installs or configures NUT; tests point this at a fake `upsc` script. |
