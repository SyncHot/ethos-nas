# VM-based isolated QA environment (spec)

Status: **implemented** — Forgejo issue #47. A disposable EthOS appliance runs inside a VM managed by
the `vmm` package; the test suite targets it through forwarded ports. Production (`:9000`), host state
and the real user accounts are never touched.

## Host rule — the QA VM lives only on 192.168.50.119 (qwen4)

Everything — ticket-loop, code/tests, the QA VM, Playwright — runs **only** on qwen4
`192.168.50.119` and its QA VM `vm-0fe778` there (VMM loopback `http://127.0.0.1:8095` **on .119**,
guest API `http://192.168.50.119:18190`, SSH `qa@192.168.50.119:18191`). The NAS `192.168.50.215`
local `ethos-vmm` container is **NOT** the QA VM (empty registry, port 8101): never run ticket-loop
or `scripts/qa-vm-*.sh` on `.215`, and never recreate a VM there. Both helpers refuse to run on a
host without the `.119` address when their targets are localhost/127.0.0.1 (issue #226).

## Why

Host-level test runs (isolated instance on a temp port) still share the host filesystem, service user
and network. A VM gives a true appliance boundary: its own `/opt/ethos-nas`, its own data dir, its own
PAM stack — and a **dedicated test user** (`qa`) whose credentials are throwaway.

## Components

| Piece | Where |
|---|---|
| VMM package | native package `vmm` (container `ethos-vmm`), control plane `http://127.0.0.1:8095` (loopback, no auth), console host port 32769 → 8094 |
| Appliance image | `ethos-os-0.3.1-amd64-nas.img.xz` in `/mnt/SharedDrive/vm-images/` (built by `~/apps/compose/ethos-os-release`) |
| VM | name `ethos-qa`, id `vm-0fe778` (canonical on qwen4 `.119`; earlier `vm-5625d9` no longer exists), 2 vCPU / 6144 MB / UEFI / KVM, disk `/home/ethos-vm/vm-0fe778/disk0.qcow2` on NVMe (40 GB — resized from 8 GB on 2026-12-13 via `qemu-img resize` + guest `growpart`/`resize2fs`) |
| Port forwards | host **18190** → guest 9000 (API/UI), host **18191** → guest 22 (SSH) |
| Test user | `qa` (role admin) — created by the first-boot claim wizard with a **throwaway** password |
| Credentials | `~/.config/ethos/test-password.env` (mode 600), sourced by `~/.bashrc` and `~/.profile`; exports `ETHOS_TEST_BASE=http://localhost:18190`, `ETHOS_TEST_USER`, `ETHOS_TEST_PASSWORD` |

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

- **Health first:** `./scripts/qa-vm-ctl.sh status` and `health --wait 120`. `:18190` returning
  401/200 is up; an open `:18191` alone is not evidence. VMM `running` + no HTTP = wedged VM →
  `stop`/`start` or `restore` (see below). Record evidence in the ticket.
- **Latest release baseline (issue #504):** after every core release the QA VM is kept on the
  latest signed release from `origin/master:releases/index.json` (Ed25519-verified) by
  `scripts/qa-vm-sync-release.sh`, run by the user timer `ethos-qa-vm-release-sync.timer`
  (`OnUnitActiveSec=2min`, same `/tmp/ethos-qa-vm.lock` as the suite). The synced tree writes
  `/opt/ethos-nas/.ethos-release` as `<version> <git_sha_full>`; a matching marker is a no-op, while
  a `--wip` sync removes it and the next timer tick restores the released tree. Run
  `./scripts/qa-vm-sync-release.sh` manually to sync immediately, or inspect
  `systemctl --user status ethos-qa-vm-release-sync.timer` / `…service`. The timer lives on qwen4
  `192.168.50.119` only and keeps `.venv`, updating its requirements stamp when needed.
- **Filter-first, full suite per ticket:** derive targeted tests with `--changed --print-filters`,
  review the list, then `--filter`/`--wip --changed` while iterating. Before push/release, run the
  **full suite on the synced tree for every ticket** (per-ticket gate — do not batch tickets or
  defer the full run to every ~10th ticket), and also before a release cut / after a cross-cutting
  change.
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
  `sshpass -e` with `SSHPASS`. The VM SSH user is **`qa@localhost:18191`**; `~/.ssh/ethos-qa` is
  only the key filename, never use `ethos-qa@...`.
- **Recovery:** `./scripts/qa-vm-ctl.sh restore [snapshot]` stops, verifies the snapshot checksum
  when `.sha256` exists, copies the baseline back, starts, waits for health and re-applies key +
  `UMask=000` best-effort (`--no-setup` to skip). Defunct qemu children are a VMM leak — restart
  `ethos-vmm` only while the VM is stopped and note it in the ticket.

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
requires `sshpass` on the test host. On qwen4 `sshpass` lives in `~/.local/bin`; `scripts/qa-vm-run.sh`
prepends `$HOME/.local/bin` to PATH (issue #733) so non-interactive sessions resolve it without
manual exports. Guest scripts run under `umask 000` so the `ethos-nas` service
user can operate on fixtures created by `qa` (see the UMask caveat below).

### ethos-packages gate — `--repo ethos-packages` (issue #373)

The orchestrator (`ticket-loop`) requires level-1 evidence of `N/M test files passed` before closing
tickets with runtime changes in **ethos-packages** too. The same runner produces it:

```bash
cd ~/apps/compose/ethos-nas
./scripts/qa-vm-run.sh --repo ethos-packages --wip    # candidate tree; drop --wip for HEAD
```

It syncs the ethos-packages tree (`~/apps/compose/ethos-packages`, override `ETHOS_PACKAGES_REPO`)
to `~/ethos-packages` on the VM as user `qa` (no root, `.git` never shipped), runs
`.github/scripts/validate_repo.py` with the ethos-nas venv python (cryptography + PyYAML), then runs
every repo `test_*.py` on the VM in its documented invocation style (unittest-style via discovery
from the repo root; script-style directly from its own directory) with one retry for intermittent
guest-load flakes. It prints `N/M test files passed(, K skipped)` — the exact format `run_tests.py`
emits and the orchestrator's evidence detection recognizes — and exits non-zero when any file or
validate_repo fails. The suite is small (~1 min), so it always runs fully: `--filter` is rejected,
`--changed` is a no-op, and the ethos-nas API health/APP_VERSION checks plus the post-run wedge check
do not apply (SSH is the transport; no package installs happen).

Two files are excluded from the VM run (documented inline in the script): `tests/test_compat.py`
(resolves pinned refs through the full `.git` history — 100 MB, never synced; host pre-check:
`python3 tests/test_compat.py` from ethos-packages) and `vmm/tests/test_edit.py` (hardcodes vcpu=4;
the engine caps vcpu at `os.cpu_count()` and the QA VM has 2 vCPUs — deterministic environment
failure, passes on ≥4-core hosts).

## Syncing current code into the VM (manual fallback)

`scripts/qa-vm-run.sh` performs this automatically; use these steps only when the script cannot run.
The image bakes an older `ethos-nas`; after boot, sync the repo HEAD so the VM tests **current** code.
To return to the latest published release instead of a candidate tree, use
`./scripts/qa-vm-sync-release.sh` (the timer does this every 2 minutes; marker
`/opt/ethos-nas/.ethos-release`).

```bash
cd ~/apps/compose/ethos-nas
git archive --format=tar.gz -o /tmp/ethos-head.tar.gz HEAD
set -a; . ~/.config/ethos/test-password.env; set +a
export SSHPASS="$ETHOS_TEST_PASSWORD"
# Key ~/.ssh/ethos-qa is preferred when installed (qa-vm-ctl.sh install-key); else sshpass -e.
sshpass -e scp -P 18191 /tmp/ethos-head.tar.gz qa@localhost:/tmp/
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
} | sshpass -e ssh -p 18191 qa@localhost 'sudo -S -p "" bash -s'
```

Verify: `curl -s localhost:18190/api/system/status` → 401 (up), then log in as `qa` and read
`GET /api/system/version` — it must show the local `APP_VERSION`.

To test **uncommitted WIP**, sync the working tree instead of `git archive` (e.g. `tar czf` the repo
excluding `.venv`, `data/`, `node_modules/`). Prefer committing first; the VM baseline should be a
known sha.

## SSH / lifecycle

- Prefer `./scripts/qa-vm-ctl.sh ssh` (uses `~/.ssh/ethos-qa`; `setup`/`install-key` creates and
  installs it; falls back to `sshpass -e`). Manual SSH: `ssh -i ~/.ssh/ethos-qa -o BatchMode=yes -p
  18191 qa@localhost` or, with `SSHPASS` exported, `sshpass -e ssh -p 18191 qa@localhost`. `qa` is in
  the `sudo` group (password sudo via `sudo -S`); the password is throwaway, never reuse a real one.
  The key filename `~/.ssh/ethos-qa` is **not** the username — `ethos-qa@localhost` fails with
  `Invalid user ethos-qa` / `fatal: PAM user mismatch` and without `BatchMode=yes` can hang waiting
  for a password. If a restart reports the API did not come back, check `qa-vm-ctl.sh status`
  before restoring; under host load recovery can exceed the old 60 s window.
- Lifecycle: `./scripts/qa-vm-ctl.sh status|health|start|stop|restart|restore|setup`. The helper
  wraps the VMM API (`http://127.0.0.1:8095`, `POST /api/vms/{id}/action`) and bounded health
  checks. Delete via the VMM API (`DELETE /api/vms/{id}?keep_disks=1`) or the VM Manager UI.
  Recreate from the `.img.xz` if the disk gets corrupted — creation converts xz → raw → qcow2 and
  takes several minutes; first boot reaches a healthy API after ~100 s.
- The VM is disposable: nothing persistent lives inside it; state that matters belongs on the host.

## Known caveats

- **Version drift:** the image ships an older ethos-nas (0.3.1 → v2.29.1 at time of writing). Sync
  HEAD before running suites, or expect drift failures (e.g. stricter CSP on the old frontend breaks
  Playwright `wait_for_function` string evaluation with `unsafe-eval`).
- **First-boot claim:** `/api/setup/claim` accepts a username (`qa`) and only demands the setup code
  from non-private origins; over QEMU user-mode NAT (source 10.0.2.2) no code is required. Rate limit
  is 5 attempts / 10 min per client.
- **Port range:** VMM forwards are constrained to `(18190, 18194)`; if the VM is recreated, keep the
  same `guest_ports` so `ETHOS_TEST_BASE` stays valid.
- **Docker available in the guest:** Docker Engine 29.10.0 + Compose 5.8.0 run as a systemd service,
  `qa` is in the `docker` group, and the **Docker Manager** package (`ethos-docker` 1.0.8, files-only)
  is installed via `POST /api/packages/install` — compose-based ethos-packages apps can be installed
  and exercised inside the VM. (The hermetic docker tests tracked in #48 still don't need a daemon.)
- **No browser in the guest (#49):** the guest is Ubuntu 18.04 and current Playwright refuses
  chromium there (`Playwright does not support chromium on ubuntu18.04-x64`), so in-guest UI runs
  silently skip (`chromium unavailable — skipping`, exit 0 — a vacuous pass). Run browser suites from
  the **host** against `ETHOS_TEST_BASE=http://localhost:18190`; self-spawning tests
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

Two tiers, both on `/home/ethos-vm/vm-0fe778/` (NVMe; moved off the SharedDrive HDD on 2026-12-16):

1. **Factory-fresh** — the `.img.xz` in `/mnt/SharedDrive/vm-images/` is never modified. Recreating
   the VM from it (then claim + sync per above) is the ultimate rollback.
2. **Known-good baseline** — a live disk snapshot taken right after the HEAD sync:
   `disk0.clean-v2.56.14.qcow2` (3.4 GB, root-owned — QEMU in the container runs as root),
   sha256 `8bf87ea243483aef985f9a62bf26792134ef90d0e881fc2d54c247b1c7fd645a`
   (recorded in `disk0.clean-v2.56.14.qcow2.sha256` next to it).

**Take a baseline before any destructive op** (code sync, dependency changes, experiments) and tag it
with the version (`disk0.clean-vX.Y.Z.qcow2`). The VMM REST API has no snapshot endpoint; use QMP
`drive-backup` — it is **live** (no downtime) and block-layer consistent:

```bash
# runs INSIDE the ethos-vmm container; socket: /data/run/<vm_id>.qmp
docker exec -i ethos-vmm python3 - <<'EOF'
import json, socket, time
s = socket.socket(socket.AF_UNIX); s.connect("/data/run/vm-0fe778.qmp"); s.settimeout(30)
def recv(buf=b""):
    while b"\n" not in buf: buf += s.recv(65536)
    line, _, rest = buf.partition(b"\n"); return json.loads(line), rest
_, buf = recv(); s.sendall(b'{"execute":"qmp_capabilities"}\n'); _, buf = recv(buf)
s.sendall(b'{"execute":"query-block"}\n'); resp, buf = recv(buf)
# NOTE: match on inserted.file — the disk shows as type "unknown" (device e.g. virtio0), not "hd"
dev = next(b["device"] for b in resp["return"]
           if b.get("inserted", {}).get("file", "").endswith("disk0.qcow2"))
s.sendall(json.dumps({"execute": "drive-backup", "arguments": {
    "device": dev, "sync": "full",
    "target": "/vmhost/home/ethos-vm/vm-0fe778/disk0.clean-vX.Y.Z.qcow2",
    "format": "qcow2"}}).encode() + b"\n")
# wait for BLOCK_JOB_COMPLETED (offset == len); ~2 min for a 3.4 GB disk
EOF
sha256sum /home/ethos-vm/vm-0fe778/disk0.clean-vX.Y.Z.qcow2 > /tmp/x.sha256
sudo -n cp /tmp/x.sha256 /home/ethos-vm/vm-0fe778/disk0.clean-vX.Y.Z.qcow2.sha256
```

**Restore** with the helper (stop, checksum check when `.sha256` exists, copy, start, health wait,
best-effort re-apply key + `UMask=000`):

```bash
./scripts/qa-vm-ctl.sh restore disk0.clean-v2.56.14.qcow2
```

Manual equivalent = stop the VM, overwrite-copy the snapshot back, start:

```bash
curl -s -X POST http://127.0.0.1:8095/api/vms/vm-0fe778/action -H 'Content-Type: application/json' -d '{"action":"stop"}'
sudo -n cp /home/ethos-vm/vm-0fe778/disk0.clean-vX.Y.Z.qcow2 \
           /home/ethos-vm/vm-0fe778/disk0.qcow2
curl -s -X POST http://127.0.0.1:8095/api/vms/vm-0fe778/action -H 'Content-Type: application/json' -d '{"action":"start"}'
# then health-check :18190 and re-login as qa
```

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

### Host memory pressure stalls the guest (issue #329)

The QA VM shares qwen4 with the heavy LLM/agent stack (`strata-host` ~15 GB, `llama-server`,
`sd-server`). When host RAM runs out (2026-12-22 incident: swap 62–79%, PSI memory full ~12,
`pressure_guard` HARD events at 01:12 and 01:49), qemu's guest pages get swapped out and
virtio-blk writes to `disk0.qcow2` stall — the guest **wedges during heavy docker I/O**
(multi-GB `docker pull`): resident processes (EthOS HTTP) keep answering from RAM while
fork/PAM-heavy paths (sshd banner exchange, logins) hang for minutes. A hard stop/start into the
same pressured host wedges again; only a calm-host boot recovered it. The fault is **host-side
contention, not the guest kernel/overlay2** — on 2026-12-22 ~02:10, with the host calm, the same
three images (`python:3.12-alpine`, `roundcube/roundcubemail:1.7.7-apache`,
`ghcr.io/docker-mailserver/docker-mailserver:17.0.0-r10`) pulled in ~80 s total with SSH/PAM
logins staying responsive throughout (guest PSI/D-state stayed at 0).

**Correction (issue #332):** "host-side contention" was not the whole story — the same install
wedged the guest twice more on 2026-12-22 with the host calm and preflight passing. The follow-up
`cache=writeback` hypothesis below was itself superseded the same day — see
*Inbound network-path failure* further down; **host memory pressure is not the QA VM wedge cause.**

### Sustained guest write load wedges the guest even on a calm host (issue #332)

The #329 preflight does **not** cover the real failure mode. On 2026-12-22 the QA VM wedged
**three times** during the mail-server install (`POST /api/packages/install`), every time with
`preflight` passing (memavail 16–28 %, PSI memory full ≤ 0.06, host swap chronically 80–89 %):

| # | window | phase | host state at wedge |
|---|--------|-------|---------------------|
| 1 | 02:48–02:52 | compose pull (3 images concurrent) | memavail 18 %, psi_mem_full 0.00 |
| 2 | 03:09–03:12 | compose pull (retry after restore) | memavail 28 %, psi_mem_full 0.06 |
| 3 | 03:23–03:25 | **compose up — all images pre-pulled locally** | memavail 16 %, psi_io ≤ 0.6, Dirty ~3 MB |

Wedge #3 is the decisive one. After a clean **sequential** pre-pull of all three images
(`ghcr.io/docker-mailserver/docker-mailserver:17.0.0-r10`, `roundcube/roundcubemail:1.7.7-apache`,
`python:3.12-alpine`; ~2.2 GB in ~2.5 min, no wedge — host PSI io peaked ~2.2, guest SSH/PAM
responsive throughout), the install's `compose up` phase still froze the guest within ~1 min.
Host telemetry during wedge #3: qemu **idle at ~8.7 % CPU** while the guest was fully unresponsive
(API `000`, SSH banner timeout > 90 s), host PSI io/mem ≈ 0, host Dirty ~2–3 MB — and qemu RSS
had grown **1.8 → 2.7 → 4.0 GB** across the run (the 6 GB guest's writeback cache).

**What this rules in/out:**

- *not* host memory pressure alone — all three wedges happened with PSI memory full ≈ 0 and
  MemAvailable ≥ 16 %;
- *not* pull concurrency alone — wedge #3 had zero pulls left, yet still froze;
- the common factor is **sustained guest write load against qemu's `cache=writeback` disk**:
  guest pages accumulate in the host page cache charged to qemu (RSS → 2/3 of guest RAM), and
  under the chronic swap pressure the virtio-blk/writeback path stalls with the vCPUs idle.
  Guest-side confirmation (console/QMP `screendump` captured during a wedge) needs VMM-engine
  tooling; the structural fix is the VMM disk cache mode (`cache=none`/`directsync` + iothread),
  tracked in **ethos-packages** as a child of ethos-nas#332. Until it lands, heavy compose
  installs on the QA VM carry wedge risk **regardless of preflight or pre-pull**.

**Mitigations that do help (recommended, but not a guarantee):**

1. `./scripts/qa-vm-ctl.sh preflight` first — a HARD fail still means wait/restore;
2. pre-pull every image the package compose references **one at a time** (avoids the pull-phase
   wedges of events 1–2 and makes the install itself faster):

```bash
# inside the guest: pull the package compose images sequentially, then install
for img in $(grep -hE '^\s*image:' /path/to/package/docker-compose.yml | awk '{print $2}' | sort -u); do
  docker pull "$img" || exit 1
done
docker images   # verify all present before POST /api/packages/install
```

3. run heavy installs in a calm host window and watch `qemu_rss_kb` + host PSI while the job runs;
4. if it wedges: don't burn time on stop/start (it did not recover events 1–3) — go straight to
   `qa-vm-ctl.sh restore` (~40 s; wipes installed packages/images back to the snapshot).

### Inbound network-path failure — the actual #332 wedge mechanism (2026-12-22 session)

The `cache=writeback` hypothesis above is **refuted**: vmm 1.2.4 runs the QA VM disks with
`cache=none,aio=native` + dedicated iothread and the install still wedged (identical signature).
Six controlled reproductions on 2026-12-22 (mail-server install job, calm host, preflight OK)
captured guest-side evidence out-of-band during the wedges. Findings:

- **The guest is fully healthy during a wedge.** A root tracer inside the guest (streaming to a
  host listener every second, independent of SSH/API) recorded: `systemd(1)` idle in `ep_poll`,
  `sshd` in `poll_schedule_timeout`, `dockerd`/`containerd` idle in `futex_do_wait`, the EthOS
  API process (`python -m uvicorn`) in `ep_poll` with **16/65535 open fds**, zero D-state
  processes, MemAvailable ≈ 5.2 GB, swap untouched, `fork()` canary succeeding every 5 s.
  `curl http://localhost:9000/api/system/status` **from inside the guest answers (401)** while
  the same URL via the host forward times out — the service is up; only external reachability dies.
- **Inbound host forwards never reach the guest.** During wedges the guest's conntrack table
  stayed frozen (e.g. `122/262144`) although a probe opened a new connection to :18190/:18191
every ~10 s, and `ss -tn` showed zero SYN-RECV/ESTABLISHED sockets on :9000/:22. New inbound
  packets are simply not delivered; established guest→host flows keep working (the tracer itself
  streamed for minutes through a wedge).
- **qemu is healthy too:** QMP `query-status`/`screendump` respond in milliseconds during wedges,
  all qemu threads sleep normally (none in D), container CPU throttling `nr_throttled=0`, host PSI ≈ 0.
  The host-side ESTABLISHED sockets on 18190/18191 are only the host↔qemu-SLIRP leg — SLIRP
  terminates TCP locally and then fails to deliver the connection into the guest.
- **Trigger is the install job's docker churn, not raw pull load.** Sequential `docker pull` of
  the same three mail-server images (~2.2 GB) completed with SSH/API responsive throughout;
  the wedge hits within ~20–90 s of `POST /api/packages/install`, while compose creates its bridge
  network/containers (guest dmesg: veth/bridge transitions right before silence; iptables/nft
  rulesets churn every ~2 s during the window). ufw stays inactive and INPUT policy is ACCEPT —
  no guest firewall rule blocks the forwards, so the stall is in the **qemu SLIRP hostfwd /
  virtio-net inbound delivery path**, not in guest networking config.

**What this rules out (all previously suspected):** host memory pressure/swap (#329), qemu
disk cache mode (writeback vs `cache=none`), guest kernel hang/hung tasks, guest OOM/memory
exhaustion, fd/PID/thread exhaustion, daemon deadlocks, guest firewall rules, conntrack
table exhaustion. **None of the preflight signals correlate with the wedge** — it happens on a
calm host with a healthy guest.

**QEMU version upgrade does NOT fix it (refuted 2026-12-22, ethos-packages#73).** The
bookworm-backports QEMU upgrade (`da74dd2`, deployed by recreating `ethos-vmm` at 12:56 UTC;
QA VM now runs **QEMU 10.0.2**) was validated with a controlled reproduction: after a clean
snapshot restore the guest was healthy (API 401, SSH OK), then `POST /api/packages/install`
(mail-server) at 17:26 local wedged inbound delivery **~70 s later** — 48 consecutive
`api=000` probe failures over ~4 min, while the out-of-band guest tracer kept streaming every
second (`fork()` canary OK), guest conntrack expired 171→2 (zero new inbound connections ever
reached netfilter), `ss` showed zero SYN-RECV throughout, and the qemu process stayed alive but
near-idle (vCPU +0.5 % over 6 s; QMP screendump responsive). That is the identical #332
signature on the 10.0 series — the stall is **not** specific to the frozen 7.2 SLIRP. Do not
retry the version-upgrade direction; the wedge guard below remains the mitigation. (The vmm
`bootstrap.sh` comment claiming the backports upgrade fixes the stall was corrected in vmm
`91e6d6f`; 10.0.2 itself is otherwise harmless and stays deployed.)

### Resolution — tap/bridge guest networking (ethos-packages#73, deployed 2026-12-22)

The SLIRP inbound path is gone from the QA VM: `ethos-vmm` now runs with the
docker-compose **tap overlay** (`vmm/docker-compose.tap.yml`: `/dev/net/tun`,
`NET_ADMIN`, `VMM_NET_MODE=tap`) and the engine builds a per-VM tap on a
private bridge inside the container netns — qemu only moves frames, inbound
delivery is kernel netfilter/bridging (PREROUTING DNAT per forwarded port,
replacing hostfwd), and dnsmasq serves guest DHCP/DNS with a pinned MAC→IP
lease. `-netdev user` (SLIRP) remains as the automatic fallback when the tap
prerequisites are missing, and `VMM_NET_MODE=slirp` forces it. Apply on the
QA VM host (`.119`, docker via `sg docker -c …`):
`cd ~/apps/compose/ethos-packages/vmm && docker compose -f docker-compose.yml
-f docker-compose.tap.yml up -d --force-recreate` — a recreate **without**
the overlay reverts the engine to SLIRP.

Two compounding bugs surfaced during live verification and are fixed in vmm
(`802736e`, `4bdf6a2`, `2300164`):

- **Docker address-pool collision.** The first bridge subnet (172.30.0.0/24)
  sat inside docker's default pool (172.17.0.0/16 .. 172.31.0.0/16). A guest
  compose network grabbed a pool /16 containing the host-side source IP of
  DNAT'd inbound traffic; the guest treated that IP as local on its own docker
  bridge and the replies never left — the guest looked wedged from the host
  while being fully healthy (the mirror image of the SLIRP signature).
  The bridge subnet is now **10.200.0.0/24**, outside any default pool.
- **Return path.** Only guest egress was masqueraded; container→guest traffic
  kept the docker-side source. A POSTROUTING rule now masquerades everything
  leaving through `ethosbr0`, keeping the conversation on-link and inside
  conntrack. Stale persisted leases from an older subnet are reassigned
  (`netops.in_pool`).

**Verification (2026-12-22, QA VM):** with the tap path up, three consecutive
package installs (`domains`, `ethos-monitor`, `ethos-sync` — each creating a
fresh guest docker bridge network) completed with an out-of-band inbound probe
(:18190 API + :18191 SSH banner, 2 s interval) at **zero failures across 212
consecutive samples**; guest DHCP/DNS/outbound stayed healthy throughout. The
earlier SLIRP-mode probe window (single contiguous failure block) is the only
downtime in the log.

**Verification #332 close-out (2026-12-22 23:55 – 2026-12-23 00:05 host time, QA VM):**
the mail-server install that originally wedged the guest twice (#332 events 1–2)
was re-run on the tap path with all three images pre-pulled sequentially
(~60 s total). `POST /api/packages/install` (mail-server 1.0.1) completed with
job status `success` in ~10 s and the inbound probe (**179/179 samples clean**:
API `401` + SSH banner every 2 s across the whole install and container-start
window — zero failures). All three containers (mail, api, webmail) reached
`healthy`. One **package-side** gap surfaced (not a VM wedge, tracked separately
in ethos-packages): a fresh mail-server install crash-loops the `mail` container
until the first mailbox exists — docker-mailserver v17 refuses to start Dovecot
with zero accounts (`setup email add` fixes it; after adding one account all
three containers went `healthy`). The guest never became unreachable at any
point: the #332 wedge signature is gone on the tap path.

**Detection & recovery (SLIRP fallback mode; the tap path above supersedes it
on the QA VM):**

**Automated guard (issue #341):** `scripts/qa-vm-wedge-guard.sh` probes this signature
(VMM running + guest API `000` + SSH banner stall, confirmed over bounded consecutive probe
rounds) and auto-triggers `qa-vm-ctl.sh restore` + a health re-check, logging detection/recovery
timestamps to the run log (`--log`, default `/tmp/qa-vm-wedge-guard.log`).
`scripts/qa-vm-run.sh` runs it automatically in two places: when the VM API does not answer at
startup (instead of failing immediately) and after every test run (so a wedged guest is recovered
before the next session inherits it). Use `check` / `--dry-run` to probe without restoring.
Regression coverage with injectable probe failures: `tests/test_qa_vm_wedge_guard.py`. The manual
steps below remain the fallback when the guard itself fails or you drive installs by hand.

1. Symptom: during/after a package install the guest API returns `000` and SSH stalls at banner
   exchange, while `qa-vm-ctl.sh status` shows qemu running and the host is calm. Do **not** burn
   time on stop/start (it did not recover any observed wedge) — go straight to
   `./scripts/qa-vm-ctl.sh restore` (~40 s).
2. To capture evidence for a future session, run an out-of-band tracer *before* triggering the
   install (SSH/API die during the wedge, but guest→host outbound keeps working):
   - host: `python3 -m http.server`-style TCP logger on a free port (accept loop appending
     timestamped lines to a log file);
   - guest (root, `nohup`): a ~40-line python loop streaming every second — per-PID
     `/proc/<pid>/stat` state + `wchan` for `systemd`/`sshd`/`dockerd`/`containerd`/the uvicorn
     process, `ls /proc/<pid>/fd | wc -l`, `/proc/sys/net/netfilter/nf_conntrack_count`,
     `ss -tn` SYN-RECV/ESTAB counts for the forwarded ports, a `fork()` canary, and new
     `dmesg` lines — to the host logger over the guest→host path (`192.168.50.119:<port>`).
   - The frozen conntrack counter + zero SYN-RECV sockets during a wedge are the signature that
     pins the failure on inbound delivery (qemu SLIRP), not the guest.
3. Heavy installs remain risky **regardless of preflight or pre-pull**; schedule them when a
   wedge + restore (~1 min lost packages/images) is acceptable, and re-check `restore` health
   (`qa-vm-ctl.sh health`) afterwards.

Before heavy work (package installs with large image pulls):

- run `./scripts/qa-vm-ctl.sh preflight` — checks VM health, the SSH port and host memory
  pressure (MemAvailable / swap / PSI). It exits non-zero on the #329 stall signature
  (PSI memory full > 5 or MemAvailable < 10%): wait for `pressure_guard` to clear or free
  `strata-host`/`llama-server`/`sd-server`, then retry. Elevated-but-calm states only warn.
  **Note (#332, updated):** preflight cannot predict the QA VM wedge at all — the failure mode is
  a qemu SLIRP inbound stall during install-time docker churn on an otherwise calm host (see
  above). Preflight stays useful for genuine host-pressure stalls only.
- if the guest still wedges: check host pressure **first** (`free -h`,
  `cat /proc/pressure/memory`, `journalctl -u ethos-nas | grep pressure_guard`) — a stop/start
  into a pressured host just wedges again. Only after the host is calm, try stop/start; use
  `restore` as the last resort (a stop/start did **not** recover the #332 wedges — only
  `restore` did).
- never `cp` a snapshot over `disk0.qcow2` while the VM is running — use
  `qa-vm-ctl.sh restore` (it stops the VM first, then copies).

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