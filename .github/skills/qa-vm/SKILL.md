---
name: qa-vm
description: "Sync the candidate tree into the isolated QA VM and verify a change there before it ships: full suite, Playwright UI runs, service restart, snapshot/rollback. Use for any runtime change that goes to production, and when prod-only symptoms must be reproduced without touching production."
argument-hint: "What changed, and does it need UI (Playwright) verification?"
---
# QA VM — the mandatory gate for runtime changes

Spec and every command live in `docs/vm-testing.md`. This skill is the short path; open the spec
before running anything you have not run in this session.

## When to use

- Any change that will ship to production from `backend/**`, `frontend/**`, `deploy/`,
  `setup_scripts/` or a package manifest — the VM run is the gate, not optional.
- UI work: Playwright runs against the VM, never against production.
- Reproducing a bug that only appears with a real service user, real package installs or real Docker.

Docs-only and CI-only changes skip the VM.

## Procedure

1. Credentials: `set -a; . ~/.config/ethos/test-password.env; set +a` (mode 600; exports
   `ETHOS_TEST_USER=qa`, `ETHOS_TEST_PASSWORD`, `ETHOS_TEST_BASE=http://localhost:18190`). Never
   print, copy or store the password anywhere else — the env file is the only store.
2. Health: `curl -s -o /dev/null -w '%{http_code}' http://localhost:18190/api/system/status` → 401
   means up. On connection refused start the VM through the VMM control plane
   (http://127.0.0.1:8095); first boot takes ~100 s.
3. Sync the candidate tree and run tests in one step: `./scripts/qa-vm-run.sh` (HEAD),
   `./scripts/qa-vm-run.sh --wip` (uncommitted working tree), optional `--filter <area>`, or
   `--no-sync` to test the current VM build. The script sources the env file, health-checks
   `:18190`, syncs over `:18191`, reinstalls deps as `ethos-nas`, restarts the unit, verifies
   `/api/system/version` matches local `APP_VERSION`, runs `run_tests.py` against the VM and runs
   `scripts/triage_suite.py` on the saved log. Manual fallback steps live in `docs/vm-testing.md`,
   "Syncing current code into the VM (manual fallback)". Committing first keeps the VM baseline a
   known sha.
4. If you need guest root commands manually (fallback): password as stdin's **first** line, then the script:
   `{ printf '%s\n' "$ETHOS_TEST_PASSWORD"; cat <<'EOF' …script… EOF; } | sshpass -p
   "$ETHOS_TEST_PASSWORD" ssh -o StrictHostKeyChecking=no -p 18191 qa@localhost 'sudo -S -p "" bash -s'`.
5. Verify the sync before trusting results: `GET /api/system/version` (as `qa`) reports the local
   `APP_VERSION`. The appliance image bakes an older build — unsynced runs test stale code.
6. The script runs the suite (targeted filters first, Playwright UI tests from the host against the
   VM). For a manual run, set `ETHOS_TEST_BASE=http://localhost:18190` and invoke `run_tests.py`
   or a single `tests/test_*.py` directly.
7. Package-app UI QA: the VM starts with no packages; the community source (GitHub raw `index.json`,
   pinned key) is preconfigured. Install the package first (Package Center API/UI) — file-only
   packages such as ethos-editor need no runtime.
8. Report: tests run, results, synced revision, VM caveats. Only when green: push and release.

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

1. List/stop/start the VM through the VMM control plane `http://127.0.0.1:8095` (the docs in
   `docs/vm-testing.md` give the exact endpoints — stop first, never leave a half-dead VM running).
2. Restore the pristine disk image over the working one (the guest must be stopped):
   ```bash
   sudo -n cp /mnt/SharedDrive/ethos-vm/vm-5625d9/disk0.clean-v2.56.14.qcow2 \
     /mnt/SharedDrive/ethos-vm/vm-5625d9/disk0.qcow2
   ```
   (the `sudo -n` rule for this copy is pre-authorized; check the exact image name with `ls`).
3. Start the VM and wait ~100 s for first boot; then re-sync the candidate tree (step 3).

Restore the baseline snapshot **between** package/QA batches, not mid-batch. One package install at

a time — parallel installs exhaust guest RAM and Docker disk.

## Pitfalls

- Never combine `<<< "$PW"` with a heredoc over ssh — the heredoc wins and sudo receives the script
  as the password (`Sorry, try again` / `no password was provided`).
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

## Verification

- Targeted tests and the fast suite pass inside the VM; Playwright green where UI changed.
- `GET :18190/api/system/status` → 401 and `GET /api/system/version` shows the synced `APP_VERSION`.
- Report names the tests run, the VM revision synced, and anything skipped.
