---
name: qa-vm
description: "Sync the candidate tree into the isolated QA VM and verify a change there before it ships: full suite, Playwright UI runs, service restart, snapshot/rollback. Use for any runtime change that goes to production, and when prod-only symptoms must be reproduced without touching production."
argument-hint: "What changed, and does it need UI (Playwright) verification?"
---
# QA VM — the mandatory gate for runtime changes

Spec and every command live in `docs/vm-testing.md`. This skill is the short path; open the spec
before running anything you have not run in this session.

**Host rule:** the QA VM (`vm-0fe778`) exists **only** on qwen4 `192.168.50.119` — ticket-loop,
tests and Playwright run there, never on the NAS `192.168.50.215` (its local `ethos-vmm` is not the
QA VM). Both helpers fail fast on a host without the `.119` address when their targets are
localhost/127.0.0.1 (issue #226).

**Release baseline (issue #504):** the user timer `ethos-qa-vm-release-sync.timer` runs
`scripts/qa-vm-sync-release.sh` every 2 minutes and keeps the VM on the latest signed release from
`origin/master:releases/index.json`. A `--wip` sync removes `/opt/ethos-nas/.ethos-release`, so the
next tick restores the released tree; run the script manually to sync immediately, or inspect
`systemctl --user status ethos-qa-vm-release-sync.timer` on qwen4. The script shares
`/tmp/ethos-qa-vm.lock` and skips a tick when a suite holds it.

## When to use

- **Any runtime change that will ship to production** from `backend/**`, `frontend/**`, `deploy/`,
  `setup_scripts/` or a package manifest — the VM run is the gate, not optional.
- UI work: Playwright runs against the VM, never against production.
- Reproducing a bug that only appears with a real service user, real package installs or real Docker.

**Local = iteration, VM = gate.** A local `run_tests.py` instance (free port + temp data dir) or
`./start_server.sh` (:9001) is allowed for fast feedback on pure app logic, but is never gate
evidence: it runs as `marcin` on the host, so permission/PAM/auth behaviour can pass vacuously.
Take the same tests through the VM gate before push/release.

**System-level changes are VM-only — never exercise them against host paths:** PAM/auth/login and
multi-user (`authz_gaps`, `users_api`, `user_isolation`, `files_nonadmin_path`, `shares_*`),
service user / permissions / ACLs (`fixture_permissions`, `path_scope*`, `shares_acl`),
systemd/restart/shutdown (`graceful_shutdown`, `health_monitor`, `startup_guard`,
`update_running_identity`), root helpers / sudoers (`*_helper` for update, system_deps, provision,
set_password, samba_accounts, user_accounts, os_image, os_update; `setup_crontab_group`), host
deps / packages / Docker / firewall / network (`system_deps*`, `packages_*`, `docker_*`,
`firewall_access_control`, `network`).

Docs-only and CI-only changes skip the VM. Three-tier flow and category list:
`docs/development-flow.md` §4.

## Procedure

1. Credentials: `set -a; . ~/.config/ethos/test-password.env; set +a` (mode 600; exports
   `ETHOS_TEST_USER=qa`, `ETHOS_TEST_PASSWORD`, `ETHOS_TEST_BASE=http://localhost:18190`). Never
   print, copy or store the password anywhere else — the env file is the only store.
2. Health first: `./scripts/qa-vm-ctl.sh status` and `./scripts/qa-vm-ctl.sh health --wait 120`
   (`curl -s -o /dev/null -w '%{http_code}' http://localhost:18190/api/system/status` → 401/200
   means up; an open `:18191` alone is not evidence). On connection refused/unhealthy start or
   recover with `scripts/qa-vm-ctl.sh start` / `restore`; first boot takes ~100 s. A wedged VM
   (VMM running, no HTTP) needs stop/start or restore.
3. **Filter first; tiered gate.** Review the targeted selection with
   `./scripts/qa-vm-run.sh --changed --print-filters`; run `--wip --changed` (plus explicit
   `--filter <area>` guards when needed) on the synced tree before push/release for **every ticket**.
   The **full suite** (`./scripts/qa-vm-run.sh`, 224 files, ~20 min) is level 2: it runs nightly
   from the host timer (`~/.pi/agent/bin/qa-nightly`) unless disabled by the toggle in the qwen4
   monitor (`http://192.168.50.119:8090/`), not per ticket. Run the full suite manually only for a
   risky cross-cutting change or when the user/ticket explicitly asks. `--no-sync` tests the current VM
   build; `--no-restart` keeps the service running for host-only tests (version may differ, warning
   not error); `--force-pip` overrides the requirements-hash pip skip. The script sources the env
   file, health-checks `:18190`, syncs over `:18191`, reinstalls deps only when `requirements.txt`
   changed, restarts the unit (waits up to 180 s for the API under host load), verifies
   `/api/system/version` matches local `APP_VERSION`, runs `run_tests.py` against the VM (per-file
   timeout 900 s default, matching `run_tests.py`) and runs `scripts/triage_suite.py` on the saved
   log. Runs take a host flock (`/tmp/ethos-qa-vm.lock`) so two sessions cannot sync/restart/test the
   same VM concurrently (mutating `qa-vm-ctl.sh` actions share the lock); readiness polls every 5 s
   (`QA_VM_POLL_INTERVAL`, `QA_VM_API_WAIT=180`) and `tests/wait_utils.py` polls every 5 s
   (`ETHOS_TEST_POLL_SECONDS`, deadline `ETHOS_TEST_READY_TIMEOUT=300`) instead of failing on the
   first timeout. The script warns when host load is above the core count. Manual fallback steps
   live in `docs/vm-testing.md`. Committing first keeps the VM baseline a known sha. Never edit
   `scripts/qa-vm-*.sh` while another session is executing them.
4. Do not use `sshpass -p` (password in argv leaks into ps/logs) or echo the password. The VM SSH
   user is **`qa@localhost:18191`**; `~/.ssh/ethos-qa` is only the key filename, never a username
   (using `ethos-qa@...` fails with `Invalid user ethos-qa` / `PAM user mismatch`). Use
   `./scripts/qa-vm-ctl.sh ssh` (prefers `~/.ssh/ethos-qa`; `install-key`/`setup` installs it),
   `ssh -i ~/.ssh/ethos-qa -o BatchMode=yes -p 18191 qa@localhost`, or `sshpass -e` with `SSHPASS`
   exported. For guest root scripts (fallback): feed the password as stdin's **first** line, then the
   script, e.g.
   `{ printf '%s\n' "$ETHOS_TEST_PASSWORD"; cat <<'EOF' …script… EOF; } | sshpass -e ssh -p
   18191 qa@localhost 'sudo -S -p "" bash -s'`.
5. Verify the sync before trusting results: `GET /api/system/version` (as `qa`) reports the local
   `APP_VERSION`; shipped runtime changes require an exact match. The appliance image bakes an
   older build — unsynced runs test stale code.
6. The script runs the suite (targeted filters first, Playwright UI tests from the host against the
   VM). For a manual run, set `ETHOS_TEST_BASE=http://localhost:18190` and invoke `run_tests.py`
   or a single `tests/test_*.py` directly. No `sleep 570` polling and no `| tail`/`| head` masking
   exit codes; use bounded timeouts and inspect the saved log/triage output.
7. Package-app UI QA: the VM starts with no packages; the community source (GitHub raw `index.json`,
   pinned key) is preconfigured. Install the package first (Package Center API/UI) — file-only
   packages such as ethos-editor need no runtime.
8. Report: tests run, results, synced revision, VM caveats. Only when green: push and release.

## ethos-packages gate — `--repo ethos-packages` (issue #373)

The orchestrator requires the same level-1 evidence (`N/M test files passed`, zero failures) before
closing **ethos-packages** runtime tickets. Produce it with the same runner, from the ethos-nas repo:

```bash
cd ~/apps/compose/ethos-nas
./scripts/qa-vm-run.sh --repo ethos-packages --wip   # candidate tree; drop --wip for HEAD
```

What it does (same lock/SSH/credentials as the ethos-nas path, qwen4 only):

1. Syncs the ethos-packages tree (`~/apps/compose/ethos-packages`; override `ETHOS_PACKAGES_REPO`)
   to `~/ethos-packages` on the VM as user `qa` — no root, `.git` never shipped.
2. Runs `.github/scripts/validate_repo.py` (signed-repo integrity) with the ethos-nas venv python
   (has cryptography + PyYAML); a failure fails the gate.
3. Runs every repo `test_*.py` on the VM in its documented invocation style — unittest-style via
   discovery from the repo root, script-style directly from its own directory — with one retry for
   intermittent guest-load flakes. The suite is small (~1 min) so it always runs fully:
   `--filter` is rejected, `--changed` is a no-op.
4. Prints `N/M test files passed(, K skipped)` — the exact format `run_tests.py` emits and the
   orchestrator's evidence detection recognizes; non-zero exit when any file or validate_repo fails.

Excluded from the VM run (documented inline in the script): `tests/test_compat.py` (resolves pinned
refs through the full `.git` history — 100 MB, never synced; host pre-check:
`python3 tests/test_compat.py` from ethos-packages) and `vmm/tests/test_edit.py` (hardcodes vcpu=4;
the engine caps vcpu at `os.cpu_count()` and the QA VM has 2 vCPUs — deterministic environment
failure, passes on ≥4-core hosts). The ethos-nas API health/APP_VERSION checks and the post-run
wedge check do not apply (SSH is the transport; no package installs happen).

## Full-suite triage (VM mode)

`run_tests.py` marks a file PASS from its exit code alone. A script that prints `[FAIL]`/`[ABORT]`
and then `return`s instead of `return 1` still exits 0 — `tests/test_gallery.py` did exactly that on
2026-12-14 (`[FAIL] A1 GET /config — HTTP 401`, `[ABORT]`, reported `PASS`). Therefore:

1. Parse the saved log with the triage script — it flags `[FAIL]`/`[ABORT]` lines hidden by
   exit 0, classifies the known VM-only classes below and exits 1 on an unexplained finding:
   ```bash
   .venv/bin/python run_tests.py 2>&1 | tee /tmp/suite.log
   .venv/bin/python scripts/triage_suite.py /tmp/suite.log --markdown
   ```
   For a single file: `grep -c '\[PASS\]'` and `grep -n '\[FAIL\]\|\[ABORT\]'` on its log.
2. Rerun every failed/aborted file alone against the VM before classifying it (flaky vs real).
3. A file that matches none of the known classes below is a **new** finding, not baseline. A
   `CLASS NEW` row from the script is the same verdict; `--strict` also fails on known classes.
4. For any class that needs a test change (host fixtures, CSP, self-spawn), follow skill
   `test-vm-portability` — including the 77=SKIP contract for self-spawn tests.
5. A file reported `SKIP` is intentional, not a pass; record the reason in the report.

Classes seen on v2.56.22 (2026-12-14), in addition to the #47 table in `docs/vm-testing.md`:

- **Host `/tmp` fixture invisible to guest** — `Path not found: /tmp/ethos-…`; use
  `tests/fixture_remote.py` (`RemoteFixtures`) or create fixtures inside the guest.
- **Self-spawn + host PAM** (`test_appearance`, `test_surveillance`, `test_gallery_rescan`) — `qa`
  exists only in the guest, so login is 401; these need `ETHOS_TEST_BASE` support or an explicit
  exclusion.
- **Self-minted JWT from local `settings.JWT_SECRET`** (`test_gallery`) — the guest signs with
  `/etc/ethos-nas/ethos.env`, so the token is rejected; authenticate through `/api/auth/login`.
- **Stale tests vs HEAD** (docker stage order, admin-only engine status) — tracked separately.
- **Playwright CSP** — `wait_for_function("…")` raises `EvalError: … 'unsafe-eval' is not an allowed
  source`; poll with `page.evaluate("() => …")` or assert with a locator instead.
- **No hardware / QEMU NAT** (`test_health_monitor`, `test_usb_partition`, `test_network`).
- **Flaky** — rerun `test_watch_folders`, `test_notifications`, `test_file_station_login` alone.

## Hung VM / wedged guest

If SSH on 18191 or the EthOS port 18190 stops answering (boot loop, guest frozen, disk corrupt):

1. Check `./scripts/qa-vm-ctl.sh status` (state + HTTP + zombies). Stop/start via
   `./scripts/qa-vm-ctl.sh stop` / `start`; never leave a half-dead VM running.
2. Restore the pristine disk image with `./scripts/qa-vm-ctl.sh restore
   disk0.clean-v2.56.14.qcow2` (stops, checksum-checks when `.sha256` exists, copies, starts,
   waits for health, then best-effort re-applies SSH key + `UMask=000`; use `--no-setup` to skip).
   Manual copy (VM must be stopped): `sudo -n cp
   /home/ethos-vm/vm-0fe778/disk0.clean-v2.56.14.qcow2
   /home/ethos-vm/vm-0fe778/disk0.qcow2`.
3. Start the VM and wait ~100 s for first boot; then re-sync the candidate tree (step 3) and keep
   one QA evidence record. Zombie/defunct qemu children indicate a VMM leak — note them in the
   ticket and restart `ethos-vmm` only while the VM is stopped.

Restore the baseline snapshot **between** package/QA batches, not mid-batch. One package install at

a time — parallel installs exhaust guest RAM and Docker disk.

## Pitfalls

- Never combine `<<< "$PW"` with a heredoc over ssh — the heredoc wins and sudo receives the script
  as the password (`Sorry, try again` / `no password was provided`).
- Never run two QA VM suites/Playwright sessions in parallel or while the host is heavily loaded
  (other `pi`/LSP/compile jobs): login PAM can take 3–20+ s and Playwright/HTTP timeouts become
  flaky. `qa-vm-run.sh` serializes runs with flock; if a restart reports "VM API did not come back",
  check `qa-vm-ctl.sh status` before assuming the guest is wedged (it may still be recovering).
- The login response field is `token`, not `access_token`; scripts looking for `access_token` report
  a false "login failed". Role sits in the JWT payload.
- Transient `Invalid credentials` right after boot/restart (journal: `pam_unix(login:account): setuid
  failed`) — retry once the service is healthy; SSH with the same password usually still works.
- `/opt/ethos-nas` on the guest has **no `.git`** — compare shas from the host, you cannot diff inside.
- Port forwards are constrained to `(18190, 18194)`; a recreated VM must keep them.
- Install packages one at a time; parallel installs exhaust guest RAM and Docker disk. Restore the
  baseline snapshot *between* batches, not mid-batch.
- Playwright login race: a successful login triggers an inline `window.location.reload()`, and a
  `typeof window.openApp` check can pass on the OLD document — wrap the submit in
  `pg.expect_navigation(wait_until='networkidle')`, then poll
  `pg.evaluate("() => typeof window.openApp === 'function'")`. Do **not** use
  `wait_for_function("…")`: the CSP has no `unsafe-eval`, so string evaluation raises `EvalError`.
- Snapshot `drive-backup` duration scales with the **live** disk (a 7.5 GB disk produced a ~42.9 GB
  job that outlived a 300 s tool timeout). Start it detached and poll `BLOCK_JOB_COMPLETED`; a tool
  timeout does not abort QEMU. Record the sha256 only after completion.
- Auth probes: secret redaction in generated scripts can mangle `Bearer`/`token` literals into a
  masked string → silent 401 that looks like a server bug. Keep the token in an env var, send it
  with `curl`, and read the status.
- Playwright runs from the **host** against `ETHOS_TEST_BASE`; the guest has no supported Chromium
  (Ubuntu 18.04) and an in-guest run prints `chromium unavailable — skipping`, exit 0 — a vacuous
  pass, not evidence.
- Login retry race: a failed PAM login returns after ~2–3 s and its error branch clears the password
  field. Wait for the error/request to settle before typing the next password, or the retry submits
  an empty field (`test_file_station_login` timed out this way).
- Package UI selectors drift between versions (`ed-project` → `.ed-recent-row[data-path]`); dump the
  live DOM before hardcoding selectors.
- Tests must not depend on the public catalog — `run_tests.py` pins `ETHOS_PACKAGES_DEFAULT_SOURCE=0`.
- The VM is disposable; recreate from `/mnt/SharedDrive/vm-images/*.img.xz` if the disk corrupts.
- Restarting the VM or its `ethos-nas` service is pre-authorized. Production (`:9000`) is user-only.
- Never use `sshpass -p` or put the test password/token in argv/logs/commits; use `qa-vm-ctl.sh`,
  the SSH key, or `sshpass -e`. Rotate a leaked password and remove the leak.

## Verification

- Targeted tests pass first on the QA VM for the ticket before push/release (level 1); the full suite runs nightly (level 2) unless disabled in the monitor toggle
  (per-ticket gate, no ~10-ticket batching); Playwright green where UI changed (host-side against
  the VM).
- `GET :18190/api/system/status` → 401 and `GET /api/system/version` shows the synced
  `APP_VERSION` (exact match for shipped runtime changes).
- Report names the tests run, the log path, VM revision/`APP_VERSION`, triage result and anything
  skipped — one evidence record per ticket.
