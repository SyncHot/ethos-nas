# Core updates — check and apply

Status: **check + apply shipped** (2026-11-15). An admin can install the
published release from Settings → Updates; the privileged helper verifies the
signed index, applies the commit, restarts the service and rolls back on failure.

> Ubuntu **package** upgrades (apt) are a separate layer with their own helper
> and no rollback — see [`os-updates.md`](os-updates.md). Whole-system A/B image
> updates are the third layer — see [`os-image-updates.md`](os-image-updates.md).

## Why

Installed servers had no way to learn that a newer release exists: `GET
/api/system/version` returned the identity, but no UI consumed it and there was
no published list of releases. This adds one signed index and one card.

## Data model

Published in the repository at `releases/index.json` + `releases/index.json.sig`:

```json
{
  "schema": 1,
  "generated_at": "2026-11-15T12:00:00+00:00",
  "latest": {
    "version": "2.1.0",
    "git_sha": "39d271e",
    "git_sha_full": "39d271e…",
    "build": 412,
    "released_at": "2026-11-15T12:00:00+00:00",
    "notes": "What changed, shown in the card",
    "artifact": "dist/v2.1.0.tar.gz",
    "sha256": "<hex sha256 of the artifact>",
    "artifact_size": 1234567
  },
  "releases": [ /* the same shape, newest first, capped at 25 */ ]
}
```

`build` is `git rev-list --count HEAD` — monotonic, so the commit that ships the
index itself is *one ahead* of the indexed release and correctly reports
"up to date". Runtime cache: `<DATA_DIR>/update/state.json` (json_store,
schema 1), holding the last result + error.

The `artifact` / `sha256` / `artifact_size` fields (#39) describe the signed
tarball `publish` builds at `releases/dist/v<version>.tar.gz`. The index
signature covers them, so a non-git install can verify the download against
the same pinned key. Only the newest artifact is kept in `dist/`.

**The tarball is never committed to git (#331).** Release artifacts exceed
GitHub's 100 MiB per-file limit and once blocked every mirror push (GH001);
`releases/dist/` is gitignored (#336) and only `index.json` + `.sig` belong in
the index commit. Hosting the artifact for non-git installs is out-of-band
(see *Tarball installs* below).

## Trust chain

1. `scripts/ethos-release publish` signs the index with the offline Ed25519 key
   (`~/.ethos-pack/ethos-packages/repo.key`, never committed).
2. Servers verify it with the public half pinned in `backend/config.py`
   (`RELEASE_PUBKEY_B64`, shared with the package catalog); a mismatch is an
   error, never a silent success.
3. The index URL is HTTPS-only (`ETHOS_UPDATE_INDEX_URL`) and goes through
   `package_repo.get_bytes` (size cap, private-host guard, redirect re-check).

## API

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/api/system/update` | any user | Cached result; **never** a network request |
| GET | `/api/system/update/status` | any user | Helper job/result + `helper` availability |
| POST | `/api/system/update/check` | admin | Fetch + verify the index now (1 h cache) |
| POST | `/api/system/update` | admin | Write `update/request.json` and start the helper |

Response shape: `{enabled, index_url, key_fingerprint, extension_download_url,
current{version,git_sha,build,download_url}, latest|null, update_available,
checked_at, checked_at_iso, error, auto_check_hours}`.

`current.version/git_sha/build/shallow` describe the code the API process loaded:
the git identity is snapshotted once when the process imports `update_service`.
A checkout pulled ahead on disk does not change the running identity until the
service restarts, so an old process still sees the newer signed release as an
available update instead of masking it with the newer on-disk build.

`extension_download_url` is the fallback for the Browser extension card: the
public `ethos-nas-chrome-extensions` release workflow uploads the stable
`ethos-nas-downloader.zip` asset on every `vX.Y.Z` tag, so
`/releases/latest/download/ethos-nas-downloader.zip` always resolves. Override it
with `ETHOS_EXTENSION_DOWNLOAD_URL`.

`download_url` is the GitHub source archive of the release tag
(`https://github.com/SyncHot/ethos-nas/archive/refs/tags/v<version>.zip`) and is
present on both `current` and each indexed release. It is a plain download link;
the update *apply* path still uses the signed index and git, never this archive.

## Apply (root helper `ethos-update`)

`POST /api/system/update` never runs anything privileged itself. It:

1. refuses unless a check says an update is available and no job is running,
2. takes a **pre-update data snapshot** (`config_archive.take_snapshot("pre-update")`),
3. writes `<DATA_DIR>/update/request.json` (`{"action":"apply"}`, 0600),
4. spawns `sudo -n /usr/local/bin/ethos-update` detached and returns `{status:"updating"}`.

The helper is the only privileged piece and it takes **no arguments**. Installed
by `setup_scripts/setup_service.sh` under one argument-free sudoers rule; its
settings live in the root-owned `/etc/ethos-nas/update.conf` (checkout, repo
owner, service unit, data dir, index URL, public key).

Helper flow (git-checkout installs):

```
fetch signed index → verify Ed25519 (openssl) → take the signed commit
→ git fetch → git reset --hard <sha>   (as the repo owner, never root)
→ .venv/bin/pip install -r requirements.txt
→ deploy/ethos-provision applies helpers, sudoers, unit and confs
  from the same signed checkout (docs/provisioning.md)
→ systemctl restart ethos-nas
→ poll :9000/api/system/status for 90 s
```

Anything that fails — fetch, reset, dependencies, restart, or a service that
does not answer within 90 s — triggers **auto-rollback**: reset to the previous
commit, reinstall the previous requirements, restart, probe again. Progress and
the outcome are written to `<DATA_DIR>/update/{job,result}.json`; the backend
reports a successful/rolled-back result once after the restart through the
Notification Center.

The helper re-execs itself once into a transient `systemd-run --scope` unit
(`ETHOS_UPDATE_SCOPED=1`), so the `systemctl restart` it performs cannot kill it
mid-job (the unit runs with `KillMode=mixed`). An older helper lived in
the unit cgroup, was killed at its own `restart` step and left `job.json` at
`running` forever — every later update then answered 409 “already running”. The
backend now treats a `restart`/`verify` job older than the current process (or
any job idle for two hours) as **stale**, finalizes it from the checkout at
startup (`reconcile_result`) and reports the outcome once. A plain service
restart is enough to clear an already-stuck install; no state file surgery.

### When it fails (v2.29.1)

Three failure modes used to leave the Settings card polling `fetch` forever
with no progress and no error (`job.json` said `running`, `result.json` was
never written):

- **Every exit path now leaves a terminal state.** The helper installs an
  `EXIT` trap (`RESULT_WRITTEN`), so a `die` — bad signature, refused request,
  failed `runuser` — writes `result.json`/`job.json` with `status: failed` and
  the step it died in. The card shows the reason instead of spinning.
- **`job.json` carries the helper PID.** `apply_status()` treats a `running`
  job whose PID is gone as dead, synthesizes a failure result
  (`_finalize_dead_job`) and clears `request.json`, so a crashed helper is
  noticed in seconds, not after the two-hour window.
- **The repo owner is resolved at runtime.** `/etc/ethos-nas/update.conf` is
  written once at install time, but an image is built by the builder's account
  and then claimed by the admin created at first boot — `runuser: user
  ethosadmin does not exist` aborted the helper before any result was written.
  The helper now falls back to the owner of `INSTALL_DIR` (and still refuses
  when that owner is missing).

Remote work is bounded and never interactive: `GIT_TERMINAL_PROMPT=0`, a
`FETCH_TIMEOUT` (600 s) around every `git fetch`, and explicit
`+refs/heads/*`/`+refs/tags/*` refspecs — image clones ship a *single-tag*
refspec, so a plain `git fetch` could never see a newer tag.

Limits (deliberate):

- **Restart is bounded.** The unit stops with `KillMode=mixed` + `TimeoutStopSec=30`
  and uvicorn runs with `--timeout-graceful-shutdown 10`; the lifespan sets
  `services/shutdown_state.py` first, so package services, ffmpeg renders and
  long-lived streams (music proxy, camera MJPEG, transcodes) end promptly. A
  restart therefore costs a few seconds — the 2026-11-22 update hung for the
  full 90 s default and was SIGKILLed (a music stream kept uvicorn draining while
  the supervisor respawned packages and the render queue started a new ffmpeg).
- Git checkouts only. Tarball/artifact installs are refused with a clear error.
- Code and dependencies roll back; **JSON stores do not**. A release that
  migrated a store needs the pre-update snapshot restored manually
  (`POST /api/system/config-import`).
- Privileged configuration (helpers, `/etc/sudoers.d/ethos-nas-provided`, the
  systemd unit, allowlisted `/etc/ethos-nas/*.conf`) is applied from
  `deploy/provision.json` in the same signed commit. It has its own
  backup/restore path, not git; a failed install aborts the update and restores
  the previous files. Details: [`provisioning.md`](provisioning.md).
- `git reset --hard` keeps untracked files; nothing in the data dir is touched.
- One update at a time (`flock`), and the helper never accepts a URL/ref from
  the web UI.
- Installs older than v2.10.0 still need one `sudo bash setup_scripts/setup_service.sh`
  to install `ethos-provision`. Afterwards privileged configuration follows the
  signed release automatically.

## UI

`Settings → System → EthOS NAS` card: running version + short sha, status line
("Up to date" / "Update available: v2.2.0 · sha" / "Check failed — …"), release
notes when an update exists, the last helper result, a **Download** button for
the published (or running) release source archive, an admin-only **Check for
updates** button and — when an update is available — **Update now** (confirm →
progress task → restart overlay). The card reads cached data on open; only the
buttons trigger work. Below the Android table a **Browser extension** card
shows the browser extension (Chrome/Edge/Brave/Vivaldi, MV3) with the
load-unpacked instructions. It prefers a zip deployed on this server
(`/api/app/version?app=extension` + a tokenized
`/api/app/download?app=extension` link, with the exact version in the badge);
without one it falls back to `extension_download_url` (GitHub release).

### Deploying the extension zip

The extension repository's `python3 package.py` writes
`dist/ethos-nas-downloader-<x.y.z>.zip`; copy it into `apks/extension/` of the
deployment (`apks/` is gitignored and survives updates, like the APK folders).
The newest semantic version wins; a missing zip just means the card uses the
GitHub fallback. `ETHOS_EXTENSION_ZIP_PATH` overrides the location (file or
directory) and the developer checkout's `dist/` is searched as a convenience.

## Background check

`services/update_service._loop` runs every `ETHOS_UPDATE_CHECK_HOURS` (default
24 h) and **sleeps first**, so short-lived dev/test instances never reach the
network. A newly seen `git_sha` emits one Notification Center event
(`dedupe_key=core-update:<sha>`, source `updates`, action opens Settings).

## Config

| Env | Default | Meaning |
|---|---|---|
| `ETHOS_UPDATE_ENABLED` | `true` | kill switch for the check |
| `ETHOS_UPDATE_INDEX_URL` | `…/SyncHot/ethos-nas/master/releases/index.json` | signed index |
| `ETHOS_UPDATE_PUBKEY` | pinned key | override for a fork/re-sign |
| `ETHOS_UPDATE_TTL_SECONDS` | `3600` | cache TTL |
| `ETHOS_UPDATE_CHECK_HOURS` | `24` | background cadence |
| `ETHOS_EXTENSION_DOWNLOAD_URL` | `…/ethos-nas-chrome-extensions/releases/latest/download/ethos-nas-downloader.zip` | Browser-extension fallback link |
| `ETHOS_EXTENSION_ZIP_PATH` | *(auto)* | browser-extension zip (file or folder); defaults to `apks/extension/` |

## Moving DATA_DIR (runbook)

`ETHOS_DATA_DIR` lives in `/etc/ethos-nas/ethos.env` (the unit's `EnvironmentFile`),
but the privileged helpers read their own root-owned confs: `/etc/ethos-nas/update.conf`
(`deploy/ethos-update`, `deploy/ethos-os-image`, `deploy/ethos-provision`) and
`/etc/ethos-nas/os-update.conf` (`deploy/ethos-os-update`). After moving the data
directory, **update both confs** — or simply re-run `setup_scripts/setup_service.sh`,
which since #122 prefers `ETHOS_DATA_DIR` from `ethos.env` when it rewrites them.
A stale conf is a split-brain: the backend writes `<DATA_DIR>/update/request.json`
to the new directory while the helper looks for it in the old one and fails with
`no update requested` (exit 4). Quick check for drift:

```bash
sudo grep -H '^DATA_DIR=' /etc/ethos-nas/update.conf /etc/ethos-nas/os-update.conf
sudo grep '^ETHOS_DATA_DIR=' /etc/ethos-nas/ethos.env
```

## Releasing

```bash
# after the feature commit is on master
.venv/bin/python scripts/ethos-release publish --notes "What changed"
.venv/bin/python scripts/ethos-release verify
git add releases/index.json releases/index.json.sig \
  && git commit -m "release: v2.1.0" && git push
```

Never `git add releases` — it would sweep the `dist/` tarball into history
(gitignored since #336; GH001, #331).

`publish` also builds `releases/dist/v<version>.tar.gz` from HEAD and pins its
sha256/size in the signed index — that artifact is the update transport for
installs without a git checkout (see below). It stays **local only**: the
tarball is not committed to either remote (#331).

## Tarball installs (no `.git`, #39)

An install created from a source archive has no `.git`, so the helper cannot
`git reset --hard`. For those installs `deploy/ethos-update` takes a second
path, gated on the absence of `${INSTALL_DIR}/.git`.

> **Artifact hosting (#331):** the tarball is no longer committed to git, so
> it is not served from the mirror next to `index.json`. Before updating a
> non-git install, place the locally built `releases/dist/v<version>.tar.gz`
> where `INDEX_URL` resolves (same directory as the index) out-of-band —
> otherwise the fetch 404s and the update fails closed. Git-checkout installs
> (the supported path) are unaffected.

1. Fetch the artifact named by the **signed** index (URL derived from the
   root-owned `INDEX_URL`, https-only, size-capped) and verify its sha256 —
   a mismatch fails closed before anything is touched.
2. Capture the current code tree to `/var/lib/ethos-update/prev.tar`, keeping
   `.venv` and `DATA_DIR` (which defaults to `<install>/backend/data`).
3. Overlay-extract the artifact as the repo owner — untracked files, `.venv`
   and `DATA_DIR` survive; existing files keep their ownership.
4. Continue with the usual pip install → provision → restart → health probe.

Rollback on any failure wipes the code tree (again keeping `.venv` and
`DATA_DIR`) and restores `prev.tar`, so a failed tarball update lands back on
the previous version exactly like the git path. A stale index without an
artifact field is refused with a clear message — republish first.

## Status

- [x] Signed release index + `scripts/ethos-release` (publish/verify)
- [x] `update_service` (fetch, verify, compare, cache, notify, background loop)
- [x] `GET /api/system/update`, `POST /api/system/update/check` (admin)
- [x] Settings → System card with cached status and manual check
- [x] Tests: `tests/test_update_service.py`, security invariants
- [x] Apply from the UI: helper `deploy/ethos-update`, request file, progress,
      auto-rollback, `POST /api/system/update`, `GET /api/system/update/status`,
      `tests/test_update_helper.py`
- [x] Artifact/tarball installs (no `.git`) — signed tarball transport (#39)
- [ ] Channels (stable/beta) and per-server fleet management
