# Storage App — USB Relabel & Stable Mount Points

Two improvements to the Storage app's USB tab, both aimed at making
repeated mount/unmount cycles painless so backup jobs can target a fixed `/mnt/...` path.
Everything below was verified against the code on 2026-07-14.

## Why core (boundary)

Storage/USB is **core**, not a package: format/partition/mount/relabel are host-level operations run
as the `ethos-nas` service user through the argument-free root helper `/usr/local/bin/ethos-usb-partition`
(sudoers rule owned by EthOS, spec `docs/service-user.md`), and every app — backup jobs in particular
— targets the same fixed `/mnt/...` mount points, so mount state is shared infrastructure.

The filesystem tooling is part of the **core baseline** in `setup_scripts/install.sh`
(`ntfs-3g`, `exfatprogs`, `xfsprogs`, `btrfs-progs`, `dosfstools`, `parted`), not a package's
`system_requires` — packages never install or remove baseline tools. Full decision matrix:
[`docs/app-store.md` → Storage/USB and Shares: core vs package](app-store.md#storageusb-and-shares-core-vs-package).

## Problem

1. **Folder churn under /mnt** — every Mount/Unmount cycle could create a new numbered
   folder (`usb_sdb1`, `usb_sdb2`, …, `Backup2_2`) because:
   - unmount left the mount-point directory behind;
   - lazy-unmounted entries lingered in `/proc/mounts` with the `shutdown` option and
     blocked reuse of the old path;
   - the fallback name is derived from the kernel device name (`usb_sdb1`), which changes
     when a drive gets a different letter on re-plug.
2. **No way to rename a volume** — changing a label required reformatting (data loss).

## File map

| What | Where |
|---|---|
| Mount/unmount service (+ memory) | `backend/services/usb_mount_service.py` |
| Partition ops + relabel | `backend/services/usb_partition_service.py` (`relabel_usb`, `_LABEL_TOOLS`) |
| API endpoints | `backend/routers/storage.py` — `POST /api/storage/usb/mount` (new optional `folder`), `POST /api/storage/usb/relabel` |
| Frontend UI | `frontend/static/apps/storage.js` — mount dialog with folder input, `✎ Rename` button + `openRelabelDialog()` |
| Mount-point memory file | `<DATA_DIR>/usb_mounts.json` (default `backend/data/`) — `{PARTUUID=…: "/mnt/path"}` |
| E2E test (root) | `tests/test_usb_partition.py` — sections [2], [4], [7] (relabel), [9] (stability) |

## Design

### Stable mount points (`usb_mount_service.py`)

- **Memory**: after every successful mount the chosen path is stored in
  `<DATA_DIR>/usb_mounts.json` keyed by `PARTUUID=` (or fs `UUID=` for whole-disk units).
  Thread-safe (lock + atomic replace), best-effort — a corrupt/missing file just means
  "no memory yet". Module attr `STATE_PATH` overrides the location (tests).
- **Path preference on mount**: remembered path (if free) → explicit `folder` from the
  Mount dialog → label/device-name derivation with `_2`, `_3`, … suffixes as before.
  A candidate is usable only when not currently mounted and either absent or an empty
  directory — we never hide files by mounting over a non-empty dir.
- **Unmount**: waits up to 5 s for the entry to actually leave `/proc/mounts` (lazy
  unmounts drain until the last handle closes), then best-effort `rmdir` of the now-empty
  directory. Dying entries (`shutdown` option) are excluded from "taken" via
  `_current_mount_points(include_dying=False)` so they never block reuse.
- **Forget hooks**: `forget_mountpoint(key)` is called after format (fs identity changed →
  next mount derives from the new label), partition delete, and disk re-initialize.
- fstab entries are untouched by relabel/re-mount — they key on PARTUUID/UUID, so a
  renamed volume keeps its persistent entry at the same path.

### Relabel (`usb_partition_service.relabel_usb`)

Per-filesystem label tools (no reformat, no data loss):

| Filesystem | Tool | Max len |
|---|---|---|
| ext2/3/4 | `e2label` | 16 |
| xfs | `xfs_admin -L` | 12 |
| btrfs | `btrfs label set` | 12 |
| vfat | `fatlabel` (uppercased) | 11 |
| exfat | `exfatlabel` | 15 |
| ntfs/ntfs3 | `ntfslabel` | 12 |

Flow: validate USB device → require non-empty label (`_sanitize_label`) → if mounted,
unmount (fstab untouched) → run the tool → remount at the **same** path. Missing tools
raise a clear error (e.g. `xfs_admin is not installed on this host …`).

## Missing mkfs tools — preflight hint (#402)

`setup_scripts/install.sh` declares `xfsprogs` and `btrfs-progs` in its baseline,
but hosts updated without re-running install.sh never received them: on such a host
`mkfs.xfs` / `xfs_admin` / `btrfs` are absent while NTFS/exFAT tooling is present.
`supported_filesystems()` used to hide those filesystems silently and relabel only
failed at operation time with a raw tool error.

Now the gap is surfaced instead of hidden:

- `GET /api/storage/usb` returns an **additive** `missing_filesystems` field —
  `[{value, tool, apt}]` (e.g. `[{"value": "xfs", "tool": "mkfs.xfs", "apt": "xfsprogs"}]`).
  `supported_filesystems` keeps its exact shape for existing clients.
- The Storage UI (USB tab, **admin only**) renders a hint
  `data-testid="storage-usb-missing-fs-hint"` — “XFS / BTRFS unavailable — install
  `xfsprogs btrfs-progs` …” — and the Format/Partition dialogs list the unavailable
  filesystems as **disabled** options with the package name, so operations stay
  blocked while the reason is visible.
- Source of truth: `usb_partition_service.MISSING_FS_PACKAGES` +
  `missing_filesystems()` (checks `shutil.which` per mkfs tool at request time).

### Runbook — install the missing tools

On hosts updated before #918, the baseline packages (`xfsprogs`, `btrfs-progs`,
`ntfs-3g`, `dosfstools`, `exfatprogs`, `parted`) are now provisioned automatically
during a core update via the `ethos-usb-baseline` helper (installed by
`ethos-provision`). The helper is idempotent, non-blocking, and logs warnings on
apt failure while keeping the service up.

Manual fallback (offline/failed install):

```bash
sudo apt-get update
sudo apt-get install -y xfsprogs btrfs-progs   # provides mkfs.xfs/xfs_admin and btrfs
```

No EthOS restart is needed — availability is probed per request. After installing,
refresh the USB tab; the hint disappears and the filesystems become selectable.
The automatic provisioning path is documented in `docs/app-store.md` (core baseline)
and implemented via `deploy/ethos-usb-baseline` + `deploy/ethos-update`.

## Status

- [x] `relabel_usb()` in partition service + per-fs label tools
- [x] `POST /api/storage/usb/relabel` endpoint (+ notification)
- [x] Storage UI: partition labels shown, `✎ Rename` button + dialog (max-len enforced)
- [x] Mount-point memory (`usb_mounts.json`) + reuse on mount
- [x] Optional `folder` param on `POST /api/storage/usb/mount`; Mount dialog input
  pre-filled with the remembered path (or label/device name)
- [x] Unmount: drain-wait for lazy unmounts + rmdir of empty dir; `_unmount_node` too
- [x] Forget hooks in format/delete/init
- [x] `last_mountpoint` exposed per partition (`GET /api/storage/usb`) — UI shows
  "Not mounted (was /mnt/X)"
- [x] Tests: relabel ext4/vfat/exfat (mounted + unmounted), stability section [9]
- [ ] Manual verification on a real USB drive (relabel + mount/unmount cycles)
- [x] `missing_filesystems` in `GET /api/storage/usb` + admin hint in Storage UI (#402)
- [x] Format/Partition dialogs disable unavailable filesystems with package hint (#402)
- [x] Extended volume registry (`usb_mounts.json` v2: path, label, fstype, last_seen, status) with automatic migration from the legacy bare map
- [x] Safe eject (`ejected` state retained until replug or manual Mount) + separate **Forget** volume action (`POST /api/storage/usb/forget`)
- [x] Storage guard (`backend/services/storage_guard.py`) for fstab/registry mount points, wired into `path_scope` + backup preflight
- [x] Backup preflight: unmounted USB target → `skipped` with `volume_unmounted`, no `makedirs`/tmp files on the root fs, schedule stays enabled

## Verification log

- `sudo .venv/bin/python tests/test_usb_partition.py` — see session 2026-07-14 run.
- Host tool availability: `e2label`, `fatlabel`, `exfatlabel`, `ntfslabel` present;
  `xfs_admin`, `btrfs` absent (relabel of xfs/btrfs volumes raises a clear error until
  installed).

## Auto-mount and root-filesystem safety (2027-01)

USB storage follows NAS conventions: every supported USB filesystem is
mounted automatically on boot and hot-plug, without clicking "Mount".

- `ethos-usb-automount.service` (root, installed by provisioning) scans USB
  partitions on startup and listens to `udevadm monitor --udev
  --subsystem-match=block`. New disks get a stable `/mnt/<Label>` path and a
  managed fstab entry; existing entries are migrated into the managed block,
  preserving mount-point aliases such as `/mnt/SharedDrive` and
  `/media/marcin/SharedDrive`.
- Managed fstab lines use
  `defaults,nofail,x-systemd.automount,x-systemd.device-timeout=10s`.
  `x-systemd.automount` keeps an autofs placeholder mounted when the disk is
  absent, so no process (including root services, Samba or containers) can
  fall through and write to the root filesystem. `nofail` keeps boot safe.
- Mount-point directories are created as `root:root` mode `0555`. A non-empty
  directory at an unmounted path is never hidden by a mount.
- A one-time recovery copy of `/etc/fstab` is kept at `/etc/fstab.ethos-backup`.
- `ethos-usb-automount --once` performs one synchronous scan (used for
  diagnostics/tests).

Storage UI/API mount operations use the same options and manager; paths under
managed mount points are additionally checked by the application storage guard.

### Volume registry, safe eject and guard

- `usb_mounts.json` is a v2 registry (`{"version": 2, "volumes": {key: {path,
  label, fstype, last_seen, status}}}`). Legacy bare maps
  (`{"PARTUUID=…": "/mnt/…"}`) are migrated on read; the storage guard reads
  both shapes.
- Eject (`POST /api/storage/usb/unmount`) syncs, unmounts, removes the fstab
  entry and marks the volume `ejected`. The daemon does not auto-mount it
  again until the partition receives a fresh udev `add` (physical replug) or
  the user clicks **Mount**; **Forget** removes the fstab entry, registry
  memory and empty placeholder (`POST /api/storage/usb/forget`).
- The backend storage guard verifies `/proc/self/mountinfo`: a path under a
  managed mount point is only allowed when a real (non-autofs) mount is
  present at that path and the mounted device matches the expected
  PARTUUID/UUID. Otherwise the API returns HTTP 409 with
  `X-Ethos-Error-Code: volume_unmounted` or `volume_mismatch` and a readable
  message; symlink escapes and root-fs fallback are rejected.
- Backup preflight uses the guard instead of `os.path.isdir(destination)`:
  with the disk disconnected a run is recorded as `skipped` (not `success`
  and not `Permission denied`), a single deduplicated warning notification is
  emitted per schedule/state, no directory or temp file is created on the root
  filesystem, and the next run after replug succeeds automatically.
