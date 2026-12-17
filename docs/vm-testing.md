# VM-based isolated QA environment (spec)

Status: **implemented** — Forgejo #47; **hosted on the qwen4 box since #129**. A disposable EthOS
appliance runs inside a VM; the test suite targets it through forwarded ports on
`192.168.50.119` (the NAS-local `ethos-vmm` instance is retired as the gate). Production (`:9000`),
host state and the real user accounts are never touched.

> **Where the VM runs (issue #129).** The QA VM lives on the qwen4 box `192.168.50.119`
> (12C/24T Ryzen 7900X, 32 GB RAM, `/dev/kvm`) as systemd unit `ethos-qa-vm.service` — plain
> `qemu-system-x86_64` + OVMF under KVM, **4 vCPU / 6144 MB**, disk `/var/lib/ethos-qa/disk0.qcow2`,
> baseline `/var/lib/ethos-qa/disk0.clean-v2.56.14.qcow2`, forwards `0.0.0.0:18190 -> 9000` and
> `0.0.0.0:18191 -> 22`. Lifecycle is driven by the root helper `/usr/local/sbin/ethos-qa-vm`
> (`deploy/qa-vm/ethos-qa-vm`, NOPASSWD sudoers rule for `marcin`), which `scripts/qa-vm-ctl.sh`
> calls over SSH when `QA_VM_BOX=192.168.50.119` (set in `~/.config/ethos/test-password.env`, along
> with `ETHOS_TEST_BASE=http://192.168.50.119:18190` and `ETHOS_TEST_SSH_HOST=192.168.50.119`).
>
> **Install / rebuild on the box** (once, or after a disk loss):
> ```bash
> scp deploy/qa-vm/ethos-qa-vm deploy/qa-vm/ethos-qa-vm.service marcin@192.168.50.119:/tmp/
> # on the box (sudo): install helper + unit, write /etc/sudoers.d/ethos-qa-vm
> #   marcin ALL=(root) NOPASSWD: /usr/local/sbin/ethos-qa-vm
> #   visudo -c, systemctl daemon-reload, systemctl enable ethos-qa-vm
> #   mkdir -p /var/lib/ethos-qa; copy the baseline qcow2 as
> #   /var/lib/ethos-qa/disk0.clean-v2.56.14.qcow2 + matching .sha256, and a copy as disk0.qcow2
> ```
> Then `./scripts/qa-vm-ctl.sh start` (or `restore`) and `./scripts/qa-vm-ctl.sh setup` (SSH key +
> `UMask=000`). The NAS-side `ethos-vmm` package/VM may stay for experiments but is not part of the
> gate and its disk is a fallback copy.

## Why

Host-level test runs (isolated instance on a temp port) still share the host filesystem, service user
and network. A VM gives a true appliance boundary: its own `/opt/ethos-nas`, its own data dir, its own
PAM stack — and a **dedicated test user** (`qa`) whose credentials are throwaway.

## Components

| Piece | Where |
|---|---|
| Hosting | qwen4 box `192.168.50.119` — systemd unit `ethos-qa-vm.service` (qemu 8.2 + OVMF `OVMF_CODE_4M.fd`, KVM), root helper `/usr/local/sbin/ethos-qa-vm`, files in `deploy/qa-vm/` |
| Local VMM (retired as gate) | native package `vmm` (container `ethos-vmm`), control plane `http://127.0.0.1:8095`; kept for experiments only |
| Appliance image | `ethos-os-0.3.1-amd64-nas.img.xz` in `/mnt/SharedDrive/vm-images/` (built by `~/apps/compose/ethos-os-release`) |
| VM | name `ethos-qa`, **4 vCPU / 6144 MB** / UEFI / KVM, disk `/var/lib/ethos-qa/disk0.qcow2` on the box (40 GB guest disk), VNC on box `127.0.0.1:5901` |
| Port forwards | `192.168.50.119` **18190** → guest 9000 (API/UI), **18191** → guest 22 (SSH) |
| Test user | `qa` (role admin) — created by the first-boot claim wizard with a **throwaway** password |
| Credentials | `~/.config/ethos/test-password.env` (mode 600), sourced by `~/.bashrc` and `~/.profile`; exports `ETHOS_TEST_BASE=http://192.168.50.119:18190`, `ETHOS_TEST_SSH_HOST=192.168.50.119`, `QA_VM_BOX=192.168.50.119`, `ETHOS_TEST_USER`, `ETHOS_TEST_PASSWORD` |

## One command (canonical flow)

```bash
./scripts/qa-vm-run.sh                      # sync HEAD, full suite, triage
./scripts/qa-vm-run.sh --filter auth        # sync HEAD, subset
./scripts/qa-vm-run.sh --wip --changed      # derive filters from changed files
./scripts/qa-vm-run.sh --changed --print-filters  # review selection, no VM/env needed
./scripts/qa-vm-run.sh --wip --filter logs  # sync uncommitted working tree
./scripts/qa-vm-run.sh --no-sync            # test the current VM build
./scripts/qa-vm-run.sh --no-restart --filter ui   # host-only tests, keep service stop
```

The script sources `~/.config/ethos/test-password.env`, health-checks `:18190`, uploads the tree
over `:18191`, reinstalls deps as `ethos-nas` only when `requirements.txt` changed (`--force-pip`
to override), restarts the unit (unless `--no-restart` for host-only tests), verifies
`/api/system/version` matches local `APP_VERSION`, runs `run_tests.py` with `ETHOS_TEST_BASE`,
saves the log and runs `scripts/triage_suite.py --markdown`. The manual steps below are the fallback
when the script cannot run. The script only updates the core code/service — it never installs or
removes packages. Packages are installed one at a time for QA and uninstalled manually afterwards
(plus `docker image prune -af`). Only when manual cleanup is impossible — or a state cannot be
tested manually — restore the known-good disk baseline (or recreate from the image) between
batches to return to a clean VM.

## Operational rules

- **Health first:** `./scripts/qa-vm-ctl.sh status` and `health --wait 120`. `192.168.50.119:18190`
  returning 401/200 is up; an open `:18191` alone is not evidence. `running` + no HTTP = wedged VM →
  `stop`/`start` or `restore` (see below). Record evidence in the ticket.
- **Filter-first, full-once:** derive targeted tests with `--changed --print-filters`, review the
  list, then `--filter`/`--wip --changed`; run the full suite only once as the final QA gate.
  Shipped runtime changes must have the VM `APP_VERSION` equal to local; `--no-restart` is only for
  host-only tests and keeps the old code loaded. Keep one QA evidence record per ticket (command,
  log path, `APP_VERSION`, triage markdown).
- **Bounded and honest runs:** per-file timeout defaults to 900 s (matching `run_tests.py`); no
  `sleep 570` polling, no `| tail`/`| head` masking exit codes. Playwright runs from the host against
  `ETHOS_TEST_BASE`. Runs are serialized by a host flock (`/tmp/ethos-qa-vm.lock`), and mutating
  `qa-vm-ctl.sh` actions take the same lock. The runner and tests poll instead of failing on the
  first timeout: API readiness checks every 5 s (`QA_VM_POLL_INTERVAL`, bounded by
  `QA_VM_API_WAIT=180`), `run_tests.py` polls an external instance before failing, and test
  helpers (`tests/wait_utils.py`) default to `ETHOS_TEST_POLL_SECONDS=5` with a
  `ETHOS_TEST_READY_TIMEOUT=300` deadline. The runner warns when host load exceeds the CPU
  count. Never run two suites/Playwright sessions against the single VM or alongside heavy parallel
  `pi`/LSP jobs: PAM login and Playwright timeouts become flaky under host CPU pressure. Never edit
  `scripts/qa-vm-*.sh` while another session is executing them (bash reads scripts incrementally).
- **No secrets in argv/logs:** never `sshpass -p`, never echo the password/token. Use
  `./scripts/qa-vm-ctl.sh ssh` (prefers `~/.ssh/ethos-qa`; `install-key`/`setup` installs it) or
  `sshpass -e` with `SSHPASS`. The VM SSH user is **`qa@192.168.50.119:18191`** (or
  `$ETHOS_TEST_SSH_HOST`); `~/.ssh/ethos-qa` is only the key filename, never use `ethos-qa@...`.
- **Recovery:** `./scripts/qa-vm-ctl.sh restore [snapshot]` stops, verifies the snapshot checksum
  when `.sha256` exists, copies the baseline back, starts, waits for health and re-applies key +
  `UMask=000` best-effort (`--no-setup` to skip). On the box, `restore` delegates to
  `sudo -n /usr/local/sbin/ethos-qa-vm restore <snapshot>`.
- **Host load on the box:** the qwen4 box also serves `qwen4-llama` (GPU + CPU MoE layers) — the VM
  is capped at 4 vCPU / 6 GB out of 24 threads / 32 GB. Avoid full-suite runs while a long model
  generation is in flight and never touch the GPU/broker units from QA runs.

## Running the test suite against the VM

`run_tests.py` targets an external instance whenever `ETHOS_TEST_BASE` is set (it verifies
`/api/system/status` answers, 401 counts as up) and otherwise spawns its own isolated server.

```bash
source ~/.config/ethos/test-password.env        # or rely on the shell rc lines
cd ~/apps/compose/ethos-nas
.venv/bin/python run_tests.py                                  # full suite (191 files)
.venv/bin/python run_tests.py --filter auth --filter setup     # subset
```

Per-file timeout is `--timeout` (default 300 s). Tests must never depend on the public package
catalog — `run_tests.py` pins `ETHOS_PACKAGES_DEFAULT_SOURCE=0`.

**Triage a full-suite log.** `run_tests.py` derives PASS/FAIL from the exit code alone, so a test
that prints `[FAIL]`/`[ABORT]` and returns 0 is reported as PASS. Save the log and run
`scripts/triage_suite.py` — it flags false PASSes, classifies the known VM-only classes and exits 1
on an unexplained (`NEW`) failure:

```bash
.venv/bin/python run_tests.py 2>&1 | tee /tmp/suite.log
.venv/bin/python scripts/triage_suite.py /tmp/suite.log --markdown
```

**Portability guard.** `scripts/check_test_portability.py` statically audits `tests/test_*.py` for
host-only patterns (string `wait_for_function`, self-spawn + PAM login, local-secret JWT, `/tmp/`
HTTP paths, stale `INDEX_DB`, `[SKIP]` returning 0). Existing occurrences live in
`scripts/test_portability_baseline.txt`; `--strict` lists all, `--update-baseline` refreshes after a
fix. It runs in `scripts/ci_fast.sh` and the pre-commit hook.

**Remote fixtures (issue #75).** The editor E2E (`tests/test_editor.py`) hands fixture paths to the
server API; against a guest that runs server-side, host `/tmp` paths are invisible there. When a
probe shows the server cannot see local fixture paths, the test switches to `tests/fixture_remote.py`
(`RemoteFixtures`), which mirrors the needed fs/git operations **inside the guest over SSH** so
guest-side paths go to the API. Target resolution: `ETHOS_TEST_FIXTURE_SSH="user@host[:port]"`
explicit, else derived from `ETHOS_TEST_BASE` hostname + `ETHOS_TEST_SSH_PORT` (default 18191) +
`ETHOS_TEST_USER`. Auth: password via `SSHPASS` env into `sshpass -e` (never on a command line);
requires `sshpass` on the test host. Guest scripts run under `umask 000` so the `ethos-nas` service
user can operate on fixtures created by `qa` (see the UMask caveat below).

## Syncing current code into the VM (manual fallback)

`scripts/qa-vm-run.sh` performs this automatically; use these steps only when the script cannot run.
The image bakes an older `ethos-nas`; after boot, sync the repo HEAD so the VM tests **current** code:

```bash
cd ~/apps/compose/ethos-nas
git archive --format=tar.gz -o /tmp/ethos-head.tar.gz HEAD
set -a; . ~/.config/ethos/test-password.env; set +a
export SSHPASS="$ETHOS_TEST_PASSWORD"
# Key ~/.ssh/ethos-qa is preferred when installed (qa-vm-ctl.sh install-key); else sshpass -e.
sshpass -e scp -P 18191 /tmp/ethos-head.tar.gz "qa@$ETHOS_TEST_SSH_HOST:/tmp/"
# on the guest (as root): replace code, KEEP .venv, reinstall deps, restart.
# NOTE: feed the sudo password as stdin's FIRST line, then the script — do NOT combine
# `<<< "$PW"` with a heredoc (the heredoc wins and sudo eats the script as the password).
{ printf '%s\n' "$ETHOS_TEST_PASSWORD"; cat <<'EOF'
cd /opt/ethos-nas
find . -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} +
tar -xzf /tmp/ethos-head.tar.gz -C /opt/ethos-nas
chown -R ethos-nas:ethos-nas /opt/ethos-nas
runuser -u ethos-nas -- /opt/ethos-nas/.venv/bin/pip install -q -r requirements.txt
systemctl restart ethos-nas
EOF
} | sshpass -e ssh -p 18191 "qa@$ETHOS_TEST_SSH_HOST" 'sudo -S -p "" bash -s'
```

Verify: `curl -s $ETHOS_TEST_BASE/api/system/status` → 401 (up), then log in as `qa` and read
`GET /api/system/version` — it must show the local `APP_VERSION`.

To test **uncommitted WIP**, sync the working tree instead of `git archive` (e.g. `tar czf` the repo
excluding `.venv`, `data/`, `node_modules/`). Prefer committing first; the VM baseline should be a
known sha.

## SSH / lifecycle

- Prefer `./scripts/qa-vm-ctl.sh ssh` (uses `~/.ssh/ethos-qa`; `setup`/`install-key` creates and
  installs it; falls back to `sshpass -e`). Manual SSH: `ssh -i ~/.ssh/ethos-qa -o BatchMode=yes -p
  18191 qa@$ETHOS_TEST_SSH_HOST` or, with `SSHPASS` exported, `sshpass -e ssh -p 18191
  qa@$ETHOS_TEST_SSH_HOST`. `qa` is in the `sudo` group (password sudo via `sudo -S`); the password
  is throwaway, never reuse a real one.
  The key filename `~/.ssh/ethos-qa` is **not** the username — `ethos-qa@...` fails with
  `Invalid user ethos-qa` / `fatal: PAM user mismatch` and without `BatchMode=yes` can hang waiting
  for a password. If a restart reports the API did not come back, check `qa-vm-ctl.sh status`
  before restoring; under host load recovery can exceed the old 60 s window.
- Lifecycle: `./scripts/qa-vm-ctl.sh status|health|start|stop|restart|restore|setup`. With
  `QA_VM_BOX` set (the box-hosted VM) the helper calls
  `ssh marcin@$QA_VM_BOX sudo -n /usr/local/sbin/ethos-qa-vm <action>` and probes health/SSH on
  `$ETHOS_TEST_BASE`/`$ETHOS_TEST_SSH_HOST`. Without it, it wraps the legacy local VMM API
  (`http://127.0.0.1:8095`, `POST /api/vms/{id}/action`). On the box, `systemctl status
  ethos-qa-vm` / the helper's `info` replace the VMM UI; the disk can always be re-created from the
  `.img.xz` (convert xz → raw → qcow2).
- The VM is disposable: nothing persistent lives inside it; state that matters belongs on the host.

## Known caveats

- **Version drift:** the image ships an older ethos-nas (0.3.1 → v2.29.1 at time of writing). Sync
  HEAD before running suites, or expect drift failures (e.g. stricter CSP on the old frontend breaks
  Playwright `wait_for_function` string evaluation with `unsafe-eval`).
- **First-boot claim:** `/api/setup/claim` accepts a username (`qa`) and only demands the setup code
  from non-private origins; over QEMU user-mode NAT (source 10.0.2.2) no code is required. Rate limit
  is 5 attempts / 10 min per client.
- **Port forwards:** on the box they are the qemu `hostfwd` options in `ethos-qa-vm.service`
  (`0.0.0.0:18190-:9000`, `0.0.0.0:18191-:22`); keep them when editing the unit so
  `ETHOS_TEST_BASE` stays valid. (The legacy VMM forwarded range was `(18190, 18194)`.)
- **Docker available in the guest:** Docker Engine 29.10.0 + Compose 5.8.0 run as a systemd service,
  `qa` is in the `docker` group, and the **Docker Manager** package (`ethos-docker` 1.0.8, files-only)
  is installed via `POST /api/packages/install` — compose-based ethos-packages apps can be installed
  and exercised inside the VM. (The hermetic docker tests tracked in #48 still don't need a daemon.)
- **No browser in the guest (#49):** the guest is Ubuntu 18.04 and current Playwright refuses
  chromium there (`Playwright does not support chromium on ubuntu18.04-x64`), so in-guest UI runs
  silently skip (`chromium unavailable — skipping`, exit 0 — a vacuous pass). Run browser suites from
  the NAS **host** against `ETHOS_TEST_BASE=http://192.168.50.119:18190`; self-spawning tests
  (test_app_shell_ui, test_appearance) run on the host against the synced HEAD code.
- **UMask 000 provisioning (#75):** the guest `ethos-nas` service runs as `User=ethos-nas`; with the
  default umask 022 its git operations create fixture files owned by `ethos-nas` (644), so later
  writes by the test user (`qa`) fail with `Permission denied`. Fixed on the VM with a systemd drop-in
  `/etc/systemd/system/ethos-nas.service.d/override.conf` containing `[Service]\nUMask=000`, then
  `daemon-reload` + restart. **Re-apply after recreating/restoring the VM** — `./scripts/qa-vm-ctl.sh
  setup` (also called by `restore`) does key + drop-in + restart automatically.
- **Guest layout:** `/opt/ethos-nas` is a plain file copy, **not a git repo** (sync = rsync/scp);
  `DATA_DIR` defaults to `/opt/ethos-nas/backend/data`; the unit loads `ETHOS_JWT_SECRET` from
  `/etc/ethos-nas/ethos.env` (`EnvironmentFile=-`). Auth probe gotcha: send
  `Authorization: Bearer <token>` — a masked/garbled prefix yields a silent 401 that looks like a
  server-side bug.

## Snapshots and rollback

Two tiers, both on the box in `/var/lib/ethos-qa/` (root-owned, 115 GB free on the LVM volume):

1. **Factory-fresh** — the `.img.xz` in `/mnt/SharedDrive/vm-images/` is never modified. Recreating
   the VM from it (then claim + sync per above) is the ultimate rollback.
2. **Known-good baseline** — `disk0.clean-v2.56.14.qcow2` (3.4 GB), sha256
   `8bf87ea243483aef985f9a62bf26792134ef90d0e881fc2d54c247b1c7fd645a` in the matching `.sha256`
   next to it.

**Take a baseline before any destructive op** (code sync, dependency changes, experiments) and tag
it with the version (`disk0.clean-vX.Y.Z.qcow2`) — the box helper has no live-snapshot verb, so stop
the VM, copy the disk, hash it, start again:

```bash
ssh marcin@192.168.50.119 'sudo -n /usr/local/sbin/ethos-qa-vm stop'
ssh marcin@192.168.50.119 'sudo -n cp /var/lib/ethos-qa/disk0.qcow2 \
    /var/lib/ethos-qa/disk0.clean-vX.Y.Z.qcow2 && \
    sudo -n sh -c "sha256sum /var/lib/ethos-qa/disk0.clean-vX.Y.Z.qcow2 > \
    /var/lib/ethos-qa/disk0.clean-vX.Y.Z.qcow2.sha256"'
./scripts/qa-vm-ctl.sh start
```

**Restore** with the helper (stop, checksum check when `.sha256` exists, copy, start, health wait,
best-effort re-apply key + `UMask=000`):

```bash
./scripts/qa-vm-ctl.sh restore disk0.clean-v2.56.14.qcow2
```

Manual equivalent (box helper directly):

```bash
ssh marcin@192.168.50.119 'sudo -n /usr/local/sbin/ethos-qa-vm restore disk0.clean-vX.Y.Z.qcow2'
./scripts/qa-vm-ctl.sh health --wait 120 && ./scripts/qa-vm-ctl.sh setup
```

Legacy local-VMM restore (only if the NAS-local VM is ever revived): `sudo -n cp
/home/ethos-vm/vm-5625d9/disk0.clean-vX.Y.Z.qcow2 /home/ethos-vm/vm-5625d9/disk0.qcow2` +
`POST http://127.0.0.1:8095/api/vms/vm-5625d9/action {"action":"start"}`.

## Disk space & package-batch hygiene

Lessons from the 2026-12-13 package audit (issue #51) — read before any batch install/uninstall run.

### Installer disk prerequisite

Package installs refuse when free space drops below **2048 MB**:

```text
Not enough free disk space for <pkg> on /opt/ethos-nas/backend/data: 2041 MB available, 2048 MB required. Free some space and retry
```

Grep install logs for `Not enough free disk space` to find it. The VM was resized from 8 GB to
**40 GB** on 2026-12-13 (guest root now ~39 G, ~32 G free), so the prerequisite no longer binds on a
fresh VM — but it did on the original 8 GB disk: **~17 sequential install/uninstall cycles took it from
healthy to 2.0 GB free / 73 % used**, after which *every* further install failed, including re-installs
of packages that had installed fine 30 minutes earlier.

### Docker images accumulate

Images pulled by compose packages **linger after uninstall** — heavy batches monotonically consume the
disk. Prune inside the guest after each install → audit → uninstall cycle (or at least between batches):

```bash
docker image prune -af        # qa is in the docker group; no sudo needed
# direct inspection of /var/lib/docker needs root: echo "$PW" | sudo -S du -sh /var/lib/docker/*
```

### One package at a time — never parallel

The first audit attempt installed **23 packages concurrently** and hung the whole VM (SSH + API
unreachable; a hard stop/start did *not* recover it — only the baseline restore below did). Sequential
**install → audit → uninstall → health check** ran clean for all 21 remaining packages. A 2 vCPU VM
cannot absorb parallel compose pulls/starts even after the RAM/disk resize.

### Heavy packages can exhaust RAM

`ethos-antivirus` (ClamAV) ships **without a `mem_limit`** and exhausted all 6 GB of guest RAM — the
guest froze (NAS API + SSH unresponsive, qemu RSS at the 6.0 GB cap) and needed a hard stop via the VMM
API. Before installing a heavy package:

- check headroom in the guest first: `free -m`; ClamAV alone consumed the entire 6 GB, so treat
  uncapped heavy containers (`ethos-antivirus`, possibly `ethos-git`/Forgejo) as exclude-from-audit or
  expect a freeze;
- **packages ship `restart:` policies** — a heavy container auto-starts on boot and can re-freeze the
  guest right after a hard reset, before anyone intervenes. Disable it immediately after an install
  test (`docker update --restart=no <container>` / `docker compose down`), or audit via console/VNC
  (host port 32769).

### Baseline restore belongs *between* batches

Restoring `disk0.clean-v2.56.14.qcow2` → `disk0.qcow2` + start (see [Snapshots and rollback](#snapshots-and-rollback))
brings a healthy disk back in ~30 s, but **wipes all installed packages** — it is the cleanup tool
*between* audit batches, never during one.

## Results (issue #47) — full suite vs synced HEAD, 2026-12-13

**160/191 files passed** (5209 `[PASS]` / 121 `[FAIL]` checks). Log: `/tmp/vm-full.log`.
Triage of the 31 failed files:

| Class | Files | Cause |
|---|---|---|
| Environment — host `/tmp` fixtures invisible to guest API | test_archive_extract, test_editor, test_editor_git_cross_user, test_file_manager_fixes, test_file_station_broadcasts, test_files_favorites, test_fixture_permissions, test_gallery_rescan, test_gallery_rescan_insert, test_share_links | Tests create fixture files in host `/tmp`; the guest FastAPI cannot see them (`Path not found: /tmp/ethos-…`) |
| Environment — no hardware / different network | test_health_monitor, test_usb_partition, test_surveillance, test_network | Empty sensor temps; no USB; QEMU NAT (`api=10.0.2.2 kernel=192.168.50.1`) |
| VM-incompatible test design | test_appearance | Spawns its own isolated server and logs in as `qa` against **host** PAM — `qa` exists only in the guest → 401, aborts. Needs `ETHOS_TEST_BASE` support or a documented exclusion |
| Flaky (rerun) | test_app_shell_ui, test_watch_folders, test_notifications | Timing-sensitive checks (`window did not appear`, `status=downloading`) |
| **Real stale-test drift at HEAD** → issue #48 | test_users_api, test_settings_ui, test_docker_host, test_docker_manager_api | See below. The docker tests are hermetic API-surface checks (never touch a daemon) — no Docker install in the guest needed or helpful |

### Real findings (tracked in issue #48)

- `tests/test_users_api.py` — hermetic `TestClient(app)` with stubbed PAM. Password checks fail:
  `[FAIL] weak new password is rejected with 422`, `[FAIL] repeated failures are rate-limited — 401`
  (expected 429). The stub `auth_router.pam_authenticate` no longer intercepts the
  `/api/auth/password` flow → endpoint drift between test and code.
- `tests/test_settings_ui.py` — `[FAIL] rail has 9 sections — 10`: the test's own `SECTIONS`
  constant (tests/test_settings_ui.py:128) is stale vs `frontend/static/apps/settings.js:31`,
  which now renders 10 rail sections.
- `tests/test_docker_manager_api.py` — hermetic; no daemon involved. Stale against HEAD:
  `[FAIL] engine status endpoint exists` (static check for `@router.get("/docker/engine")` —
  the route is now `@router.get("/docker/engine", dependencies=[Depends(require_admin)])`,
  backend/routers/docker.py:349) and `[FAIL] user can read engine status — 403` (endpoint is
  admin-only now; the test still expects 200 for a plain user).
- `tests/test_docker_host.py` — hermetic pipeline-order check. Stale against HEAD:
  `[FAIL] install runs deps after policy` — the canonical step order in
  backend/services/package_jobs.py:33 now inserts a `wheels` stage: `("requires", "verify",
  "download", "policy", "wheels", "deps", "deploy", "venv", "start", "done")`; the test still
  expects `deps` directly after `policy`.

Baseline snapshot taken mid-run: `disk0.clean-v2.56.14.qcow2` (see "Snapshots and rollback").