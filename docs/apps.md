# Apps reference

One short entry per app that did not have its own doc. Format: purpose, the API it uses, the state it
touches, limits, and how it is tested. Feature-specific docs live next to this file (e.g.
`docs/file-manager.md`, `docs/photos-ui-redesign.md`, `docs/kanban.md`).

Status: written 2026-11-11 (TODO.md P6-04).

> Some apps moved to Packages (`~/apps/compose/ethos-packages`, installed from the signed
> `ethos-packages` repository): the Code Editor, Git Diff, Photos, Music, Videos, Cameras,
> Docker Manager, Cleaner, Samba Shares, Kanban, Download Manager and Books. Their UI lives in the
> package; the routers and services described below stay in the core. The Editor stylesheet is still
> part of `frontend/index.html` until TODO.md P3-10 lands.
>
> The Music **phone** client is the core `/music` PWA (`docs/music-pwa.md`); the EthOS Music Android
> APK is retired and `/api/app/version?app=music` answers 404. Books has the same split: the desktop
> window lives in the package, the phone client is the core `/books` PWA (`docs/books-pwa.md`), and
> only the desktop window scans folders.

The core windows share one shell (`docs/app-ui.md`) — 218 px rail, panels, summary tiles, 11 px tables
and one status line — matching the native package windows.

| App | File | Router |
|---|---|---|
| Overview | `apps/overview.js` | `/ws/stats` (primary), `/api/system/status` (fallback), `/api/containers` (read) |
| Docker Manager | `ethos-packages/ethos-docker/frontend/app.js` (package) | `/api/docker`, `/api/containers`, `/api/images`, `/api/volumes`, `/api/compose/projects` |
| Container logs | `apps/logs.js` (unified viewer) | `/api/logs`, `/ws/logs?source=…` |
| Cleaner | `ethos-packages/ethos-cleaner/frontend/app.js` (package 2.0) | `/api/disk-clean` (scan jobs, suggestions, trash/permanent delete, cache reclaim, history) + `/api/storage/partitions`, `/api/system/storage-usage`, `/api/files/ops`; spec `docs/disk-cleaner.md` |
| Cron | `apps/cron.js` | `/api/cron` |
| Process manager | `apps/processes.js` | `/api/processes` |
| Services | `apps/services.js` | `/api/systemd`, `/api/ethos-nas-service` |
| SMART | `apps/smart.js` | `/api/smart` |
| Samba shares | `ethos-packages/ethos-shares/frontend/app-shell.js` (package) | `/api/shares` |
| Books | `ethos-packages/ethos-books/frontend/app.js` (package) + `/books` PWA | `/api/files`, `/api/files/raw`, `/api/files/download` + the package's own venv service (`docs/books.md`, `docs/books-pwa.md`) |
| Network | `apps/network.js` | `/api/network` |
| Logs | `apps/logs.js` | `/api/logs`, `/ws/logs/*` |
| Search | `apps/search.js` | `/api/files/universal-search` |
| Sharing | `apps/sharing.js` | `/api/sharing` (`docs/sharing.md`) |
| Settings | `apps/settings.js` (rail: Health · Updates · Maintenance · Users · Sharing · Security · Appearance · About) | `/api/system`, `/api/auth`, `/api/health`, `/api/app/version`, `/api/sharing` |

---

## Overview
The system resource dashboard: live gauges for CPU, RAM/swap, disk, network rate, temperature, uptime,
and container count. Resource monitoring lives here; Settings is reserved for health checks and
configuration. Throughput history lives in the Network app — Overview shows only the instantaneous
rate and a "Details →" link. A **health alert strip** (from `/api/health/status`, polled every 60 s)
surfaces failed units, near-full disks, SMART failures and high temperatures with a jump to the app
that fixes them; every card and summary tile drills into its app (CPU/RAM → Processes, disk → Storage,
containers → Services, temperature → SMART).
The primary feed is the `/ws/stats` WebSocket (one snapshot every 2 s, same counters as
`/api/system/status`); a 10 s HTTP poll covers a socket that cannot connect, and `/api/containers` is
polled every 15 s. Tested by `tests/test_stats_ws.py` (socket contract) and
`tests/test_app_shell_ui.py` (window shell).

## Docker Manager
Containers (start/stop/restart/remove), images (pull/prune/delete), volumes (prune/delete) and compose
projects (up/down/destroy, with location detection). Mutations are admin-only. Compose commands run with a
10-minute timeout; failures surface as HTTP errors, never as a 200 with an error body.

The app opens with `GET /api/docker/engine` and, when the daemon is missing, replaces the tabs with a
provisioning panel: install Docker Engine through the privileged helper (job progress), or — when the
service account was just added to the `docker` group — a **Restart EthOS** action. Admins get the
buttons; other users get the diagnosis only. See `docs/docker-manager.md`.
State: `backend/data/compose_projects.json` (via `json_store`). Tested: `tests/test_docker_manager_api.py`
(endpoints/auth), `tests/test_docker_host.py` (provisioning decisions).

## Container logs (Logs → container tab)
Streams `docker logs -f` over `/ws/logs/{name}` with a bounded ring buffer. Also exposes the host journal
and `/var/log` files under the same app. Admin-only (journal content can contain credentials).
Tested: no dedicated test (P4-05).

## Cleaner (Disk Cleaner)
Scans mount points for large/old files, then deletes a user-selected subset. Walks are capped
(`MAX_WALK_ENTRIES`), time-boxed, and run in worker threads; deletion refuses a hard-coded set of critical
roots. Admin-only. Tested: no dedicated test (P4-05).

## Cron
CRUD for crontab entries tagged `# ETHOS-CRON:{id}:{enabled}` in the service user's crontab. All
read-modify-writes are serialised by an `asyncio.Lock` and `crontab -l/-` runs off the event loop.
Schedules are validated on write by `services/cron_schedule.py` (5 fields, ranges, names and the
`@` macros), the table shows a human description plus the next run, and the dialog previews the next
three runs while typing through `GET /api/cron/preview`. Admin-only (entries execute arbitrary
commands as the service user). Tested: `tests/test_cron_schedule.py` (parser/preview) and the
security invariants (403 for non-admins).

## Process manager
Table of processes with CPU/memory, grouped by name, with cgroup→container attribution. A row opens a
detail panel (full command line, PPID, container, start time); kill offers SIGTERM or SIGKILL
(`DELETE /api/processes/{pid}?signal=`). **Admin-only** — the table exposes every user's cmdline and
argv can carry secrets, so `GET /api/processes` requires admin too and the app is hidden from
non-admins (`APP_MIN_ROLE` in `core/registry.js`). Container rows link straight to that container's
logs. Reads are cheap (single `psutil.process_iter` pass in a thread). Tested: security invariants
(403 for non-admins, 200 for admin).

## Services
One window with four tabs: **All** (containers + units), **Containers** (`/api/containers`),
**Systemd** (`/api/systemd` — list, action) and **EthOS NAS** (the unit itself through
`/api/ethos-nas-service` — status, start/stop/restart, boot toggle). Every row has a **Logs** button that
opens the one Logs viewer on that container or unit. Mutations are admin-only; port state is read from
`/proc/net/tcp`. The old **System Services** window was merged here in 2.29.0 (`openApp('systemd')` still
works and selects the Systemd tab). Tested via the security invariant suite (403 for non-admins) and
the static guards in `tests/test_app_ui.py`.

## SMART
Per-disk SMART pass/fail and summary; a disk card opens an inline detail with the full attribute table,
the change deltas the health monitor records, a 24 h temperature chart, drive self-tests
(`smartctl -t short|long|abort`, admin-only) and the drive's self-test log. History comes from
`smart_history.json` (v2 ring, `GET /api/smart/history`) — the request path never probes a disk.
Requires `smartctl`; the app hides itself when the binary is missing (see `/api/system/doctor`).
Tested: `tests/test_health_monitor.py` (trend logic) and `tests/test_smart_history.py` (store/history).

## Samba shares
Create/update/delete shares with file/directory masks and per-user/group read/write ACLs. Admins can
also set/reset or remove Samba credentials for existing Linux users; Linux accounts are never
created/deleted. Config validation uses `testparm`; reload failures restore the prior config and
surface an error. Passdb changes use the root-owned `ethos-samba-accounts` helper installed by
`setup_scripts/setup_service.sh`. Mutations are admin-only and run off the event loop. Details:
`docs/samba-shares.md`. Tested: `tests/test_shares_service.py`, `tests/test_shares_acl.py`,
`tests/test_shares_accounts_api.py`, `tests/test_shares_package_ui.py`.

## Network
Interfaces, addresses, connection details (default gateway, source IP, DNS) and the RX/TX history
sampler (`net_stats.json`, 60 s cadence) with 30 min / 2 h / 12 h windows. Each interface row shows
live RX/TX rates (5 s counter deltas), error/drop totals and copy buttons for the IP and MAC; the
connection card links admins to Firewall & Access Control. Read-only; firewall state and management
live in the Firewall app (the old "Firewall" tab and `/api/network/firewall*` were removed).
Tested: `tests/test_network.py`.

## Logs
One viewer for every diagnostic source: the unified event store (`core`, `browser`, `pkg:<id>`), host
files under `/var/log`, journald and Docker containers grouped by package. History via `GET /api/logs`,
live updates via `/ws/logs?source=…`; ingest is open to any authenticated user, everything else is
admin-only. Spec: `docs/logs.md`.
Tested: `tests/test_logs_api.py`, `tests/test_logs_ws.py`, `tests/test_logging_ui.py`.

## Search
Unified file search across the sensible roots (`/home`, `/mnt`, `/media`), name/type/size filters,
streamed results. Keeps the last eight queries, sorts by newest / name / size, and every result has an
“Open folder” action that navigates Files through `core/app-links.js`. Uses
`/api/files/universal-search`; per-role path scope applies.
Tested: `tests/test_file_manager_fixes.py` (search cases).

## Settings
Health (scheduled checks and manual scan), Updates, Maintenance, Users (PAM-seeded accounts), Security
(API key, JWT warning), Appearance (wallpapers), and About. Live resource monitoring is in Overview.
Version display comes from `/api/system/version`.
Tested: `tests/test_appearance.py`, plus the security invariants.

## Backup (Packages)
The Backup UI moved to the Packages package `backup-manager` (native window, rail layout like
AntiVirus/VM Manager). The engine stays in core behind `/api/backup` v2: dated rsync hardlink snapshots,
GFS retention, completion manifests, quick/deep verify, a single-flight queue with cancel, Docker Compose
project discovery (config + named volumes + images), restore in place or to another folder, and optional
rclone offsite replication. Admin-only. State: `backup_schedules.json` (v2), `backup_history.json` (v2),
`backup_settings.json`. Spec: `docs/backup.md`. Tested: `tests/test_backup_engine.py`,
`tests/test_backup_api.py`, `tests/test_backup_logic.py`.

## Packages
Signed static repositories (Ed25519 index + sha256 artifacts), compose-only packages, catalog with
categories/search, detail modal, install/update/uninstall jobs with live progress/logs, source manager
with trust badges, and an Updates tab. Admin-only mutations; unverified sources require an explicit
opt-in. Spec and publishing guide: `docs/packages.md`. Tested: `tests/test_package_logic.py`,
`tests/test_package_repo.py`, `tests/test_pack_cli.py`, `tests/test_packages_api.py`.
