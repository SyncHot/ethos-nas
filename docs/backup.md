# Backup Manager v2 — spec & handoff

Versioned backups for folders and Docker Compose projects. **The UI is the Packages app
`backup-manager`** (native window, AntiVirus-style rail); the engine lives in EthOS core so it can use
the `ethos-nas` service user, docker access and `path_scope`. Verified against the code on 2026-11-14.

## File map

| What | Where |
|---|---|
| API (`/api/backup`, admin-only) | `backend/routers/backup.py` |
| Schedules/history/settings stores | `backend/services/backup_store.py` |
| On-disk layout + legacy migration | `backend/services/backup_layout.py` |
| Engine (rsync/docker/verify/restore) | `backend/services/backup_engine.py` |
| Docker discovery + volume/image archives | `backend/services/backup_docker.py` |
| EthOS package payload (schedule type `packages`) | `backend/services/backup_packages.py` |
| rclone offsite replication | `backend/services/backup_remote.py` |
| Process/cancellation plumbing | `backend/services/backup_proc.py` |
| Queue + notifications + history | `backend/services/backup_jobs.py` |
| Scheduler, catch-up, weekly digest | `backend/services/backup_scheduler.py` |
| Cron parser (shared, extracted) | `backend/services/cron_utils.py` |
| Package UI | `~/apps/compose/ethos-packages/backup-manager/frontend/app.js` |
| Tests | `tests/test_backup_engine.py`, `test_backup_api.py`, `test_backup_logic.py` |

## Data model

`backup_schedules.json` v2 — `{version, schedules: [...]}`. A schedule carries `id, name, type
(folder|docker-compose|packages), enabled, cron, source, destination, options, retention,
verify_after_run, skip_if_missing, remote, last_run_at/last_status/last_generation/last_error,
last_scheduled_at`. A `packages` schedule has **no** `source`: what it protects is chosen from the
installed packages (`options.packages`, `null` = all of them).

- `retention`: `{keep_last, keep_daily, keep_weekly, keep_monthly}` (0–365, default 0/7/4/6).
- `options`: `exclude[]`, `exclude_defaults`, `preserve_acls`, `min_free_gb`; docker adds `projects`
  (`null` = every running project under the source), `include_volumes`, `include_images`, `quiesce`;
  packages adds `packages` (`null` = every installed package), `include_volumes`, `include_images`
  and `quiesce` (**default on** — a package database must be consistent).
- `remote`: `{enabled, remote, path, keep_days, bwlimit}` — rclone mirror of the newest generation.

`backup_history.json` v2 — newest first, capped at 200. Entries add `op_id`, `generation`,
`bytes_copied`, `files_total`, `remote_status`, `verify`.
`backup_settings.json` v1 — new-schedule retention/verify defaults, weekly digest.
A v1 store is migrated by `json_store` (`migrate=`), which also keeps a `.v1-<ts>.json` backup.

## On-disk layout

```
<destination>/<basename(source)>/                    folder schedules
<destination>/docker/<basename(source)>/             docker schedules
<destination>/packages/ethos-packages/               package schedules (stable name)
  snapshots/<YYYY-MM-DDTHH-MM-SS>/
    data/…                                           folder payload
    projects/<project>/{config,volumes,images}/       docker payload
    packages/<id>/{app,data,volumes,images,record.json}   package payload
    packages/_core.json                              sources + system-deps + package settings
    manifest.json
  .tmp-<op_id>/                                      workspace (renamed on success)
  .ethos-backup.json                                 layout marker
```

- A generation is renamed into `snapshots/` only after `manifest.json` is written, so an interrupted
  run can never look complete.
- `ensure_layout()` migrates the pre-2.0 layout once: old payload is renamed into a `legacy`
  generation (no copy). Legacy generations are protected until two native generations exist.
- The manifest records status, counts, sizes, rsync stats, docker volumes/images (sha256), verify and
  remote results.

## Backup mechanics

- rsync arguments: `-aHA --numeric-ids -S --delete --info=progress2 --no-inc-recursive
  --partial-dir=.ethos-partial --link-dest=<previous>/data`. A retry without `-A` happens when the
  destination filesystem rejects ACLs.
- Default excludes: `.ethos-partial`, `lost+found`, `#recycle`, `@eaDir`, `.Trash-*`, `.snapshot`,
  `.snapshots`, `.gvfs`.
- Progress lines (`NN%` + bytes) update the operation handle; the package UI shows the shared
  `core/progress.js` panel via `ctx.progress.startTask`.
- Preflight checks the destination, free space (`min_free_gb`) and hardlink support. A missing
  destination is a clean `skipped` run when `skip_if_missing` is set (USB unplugged), not a failure.
- Docker projects are grouped by `com.docker.compose.project` labels and filtered by
  `...working_dir` inside the source. Config is an rsync snapshot; volumes are tarred through a
  throwaway `alpine` container (`--numeric-owner`, temp+rename, sha256); images are re-hardlinked
  when the image id is unchanged. `quiesce` stops/starts project containers around the volume step.
- Retention is GFS: newest + `keep_last` + newest per day/week/month. Pruning runs only after a
  successful run and never below two complete generations.
- Verify: quick (`rsync -rlptn --delete --itemize-changes`, size/mtime) after each run when enabled;
  deep (`-c`) on demand. Docker volumes/images are sha256/tar-integrity checked on deep verify.
- Restore: in-place first creates a `pre-restore` generation (abort if it fails), then merges by
  default; `delete_extra` makes an exact copy. Docker restore stops project containers, restores
  config/volumes/images, then starts them again. `to_folder` restores into a chosen folder without a
  pre-snapshot.
- Failure handling (2026-12): a failed rsync is summarised from the **first** error lines, not the
  tail — `rsync exit 23: 2 path(s) unreadable by the ethos-nas service user: <paths> — grant it read
  access (docs/service-user.md) or add them to the schedule's exclude list`. The full error lines go
  to the event log (`logger.error`), so the journal keeps what the 500-char history entry cannot.
  One unreadable compose project no longer aborts the whole docker-compose run: the project is
  dropped from the snapshot (`docker.failed`), the other projects are still captured, and the run
  is a **success with warnings** — `warnings[]` in the manifest, history entry and
  `last_error`, plus a warning toast instead of a success toast (the weekly report counts them).
  A run where *every* project fails is still a failure. Verify messages use the same summary.
  The `packages` type behaves the same way: a package whose `app/` or data folder cannot be copied
  (or whose volume/image archive fails) is dropped (`packages[].failed`), its half-written payload
  removed, and what it stopped is started again **immediately** — not at the end of the run — so a
  failed package no longer leaves its service down for the rest of the backup and no longer throws
  away the other packages' snapshots. `docs/packages.md` §data folder explains why a root-running
  container (Home Assistant's `0700 .storage`) makes a package unreadable.
- **Packages** (`type: "packages"`). The project of a package *is* its id (`docker compose -p <id>`),
  so discovery reuses `backup_docker.discover_projects()` matched by name; the payload is
  `app/` (rsync of `<DATA_DIR>/packages/apps/<id>`, minus `.wheelhouse/`), `data/` (rsync of the
  record's `data_dir` — also outside `DATA_DIR`, e.g. `/mnt/.../<id>`), volume tars, image tars and
  `record.json` (the installed record **including `settings_values`**, i.e. passwords/tokens; the
  destination is admin-chosen and unencrypted — the wizard says so). `packages/_core.json` adds
  `sources.json`, the system-deps ownership map and the package settings store.
  A package that is stopped right now keeps the volume list of the previous generation, so its
  volumes are not silently dropped. A run is refused while an install/update job is active for a
  selected package, and a package whose containers cannot be stopped fails the run (the data is
  consistent or the backup does not claim to be).
- **Package restore** is in place only (`to_folder` answers 400): stop → `app/` → `data/` → volumes →
  images (a missing tar is a warning; `Packages → Update` reinstalls) → record → start. A **missing**
  record is registered again (`installed.json`, inside `system_scope`) and the package started with
  `compose_action(..., "start")`, which regenerates the port/GPU override — that is how a rebuilt NAS
  comes back. An **existing** record is never overwritten, so passwords changed later survive; the
  data is written to the record's *live* `data_dir`, not to the path an old snapshot remembers.
  `_core.json` is merged (missing sources / ownership entries / settings keys only).
- Offsite: `rclone sync <generation payload> <remote>:<path>/latest/ --checksum
  --backup-dir <remote>:<path>/history/<generation>`, then prunes history older than `keep_days`.
  Failure is a warning (`remote_status=failed`); the local backup stays successful.

## API (v2)

| Method | Path |
|---|---|
| GET | `/api/backup/meta` (API version + capabilities) |
| GET | `/api/backup/overview` (summary, destination usage/free, recent runs) |
| GET | `/api/backup/settings`, PUT `/api/backup/settings` |
| GET/POST | `/api/backup/schedules` |
| PUT/DELETE | `/api/backup/schedules/{id}` (`?delete_data=true` removes snapshots) |
| POST | `/api/backup/schedules/{id}/run` → 202 `{op_id, queued}` |
| POST | `/api/backup/schedules/{id}/dry-run` → 202 |
| GET | `/api/backup/schedules/{id}/generations` |
| POST | `/api/backup/schedules/{id}/generations/{gen}/verify` |
| POST | `/api/backup/schedules/{id}/restore` |
| GET | `/api/backup/status` (running op + queue) |
| POST | `/api/backup/cancel` |
| GET | `/api/backup/history?limit&offset` |
| GET | `/api/backup/packages` (installed packages for the wizard: runtime, data folder, size) |
| GET | `/api/backup/docker/projects?source=` |
| GET | `/api/backup/remotes`, POST `/api/backup/remotes/test` |
| GET | `/api/backup/destinations/check?path=` |

Admin router (`require_admin`) plus `scope_request`/`path_scope.sanitize`. Only one operation runs at
a time; further requests are queued (depth 20) and a duplicate schedule/kind returns 409.

## Scheduling

20 s tick. `last_scheduled_at` is persisted per schedule, so a restart cannot re-fire a minute.
A run missed while the service was down is queued once after startup (24 h window). The weekly digest
is emitted through `emit_event` on the configured weekday/hour.

## Package UI

`backup-manager` is a **files-only native package** (`compose: null`): no container, no port, no proxy.
It calls core `/api/backup/*` with `ctx.apiFetch`. Sections: Overview, Schedules (3-step wizard +
Advanced), Restore (generation list, in-place/other folder, merge/exact), Activity, Settings
(defaults, rclone remotes, package info). Both themes, 218 px rail collapsing below 780 px, polling
2 s while a job runs and 20 s idle, timers guarded by `container.isConnected`.

## Ryzyka integralności

- **Nieatomowy zapis paczek**: `backend/services/backup_packages.py::_write_json` używa `Path.write_text(json.dumps(...))` bez pliku tymczasowego i bez `fsync`. Zapis `record.json` i `_core.json` dla każdej paczki może zostać przerwany w trakcie zapisu, pozostawiając plik częściowy/nieparsowalny. Pozostałe artefakty generacji są publikowane atomowo (tmp+rename), więc uszkodzenie dotyczy wyłącznie metadanych paczek.
- **Brak weryfikacji checksum po stronie remote**: replikacja offsite (`backend/services/backup_remote.py`) buduje `rclone sync <local> <remote>/latest --checksum --backup-dir …`. `--checksum` porównuje hashe po stronie lokalnej i remote, ale po zakończeniu synchronizacji nie następuje niezależny odczyt manifestu z remote ani weryfikacja post-sync. Uszkodzenie w trakcie transferu, błąd dysku remote lub częściowy zapis może pozostać niewykryty do momentu restore.
- **Pełny dysk / brak miejsca w trakcie rsync**: preflight sprawdza `min_free_gb` przed startem, ale nie chroni przed zapełnieniem w trakcie długiego rsync. W takim przypadku generacja może zostać oznaczona jako niekompletna, a workspace `.tmp-<op_id>` może pozostać nieoczyszczony do kolejnego uruchomienia.
- **Ryzyko rozjazdu manifestu**: atomowość publikacji manifestów i workspace jest zapewniona przez `_write_json_atomic` (tmp+fsync+os.replace) oraz rename workspace → `snapshots/`. Jednak nieatomowy zapis `record.json/_core.json` w paczkach może doprowadzić do sytuacji, w której manifest wskazuje kompletny zestaw paczek, a jeden z plików `record.json` jest uszkodzony.

## Status

- [x] v2 stores + v1 migration + legacy layout migration
- [x] rsync hardlink generations, atomic publish, completion manifest
- [x] GFS retention + protected legacy generation
- [x] queue, cancel, missed-run catch-up
- [x] quick/deep verify (folder + docker archives)
- [x] restore in place (pre-restore generation) / to another folder / exact
- [x] Docker project auto-discovery, volumes and images
- [x] Schedule type `packages`: app folder + data folder + volumes + images + record, full restore
      with record re-registration, `_core.json` merge-only, `GET /api/backup/packages` (API v3)
- [x] Live E2E on 2026-11-28 (isolated instance + real Docker): installed `ethos-rss`, snapshot to a
      host folder, deleted the package with volumes/images/data, restored → record re-registered,
      app back, container `running`/`healthy`; 19/19 checks. Guards: the E2E refuses to run when the
      package's compose project already exists on the host. Volume archives are now written by the
      core process (`docker run … tar -czf -` piped to a file) instead of a container writing into
      the destination, which left root-owned archives the service user could not hash/rename on a
      folder with an ACL.
- [x] rclone mirror + 30-day remote history
- [x] failure reporting: first-error summaries with the unreadable paths, per-project isolation in a
      docker-compose run (success + `warnings` instead of one project aborting the run)
- [ ] Live E2E against the real `Backup1`/`Backup2` schedules after the next production restart
- [x] package UI, package published (1.0.0), built-in app removed + layout migration
- [x] rclone moved from core baseline to `backup-manager`'s `system_requires` (auto-provisioned
      through `ethos-system-deps` on package install/update); docs updated
- [ ] Live E2E against the real `Backup1`/`Backup2` schedules after the next production restart

## Deferred

Encryption at rest, restic/borg repositories, bandwidth windows, VM disk backups, btrfs/ZFS snapshot
integration (TODO F-05), per-file restore from the UI (browse the generation in Files), and
auto-pinning a newly installed package icon on the desktop. For packages: the core state owned by a
`files` package (Cameras' recordings/stores — covered by the configuration export) and re-creating a
package on a host with a different `<DATA_DIR>` (`venv/` paths are absolute, so such a package needs
Uninstall → Install).
