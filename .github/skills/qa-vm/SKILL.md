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

1. `source ~/.config/ethos/test-password.env` (exports `ETHOS_TEST_BASE=http://localhost:18190`,
   `ETHOS_TEST_USER`, `ETHOS_TEST_PASSWORD`; port forward 18191 → guest SSH).
2. Sync the candidate tree into the guest per `docs/vm-testing.md` ("Syncing current code into the
   VM"): tar/scp to `qa@localhost:/tmp/`, then the guest script that replaces `/opt/ethos-nas`,
   keeps `.venv`, reinstalls deps and restarts the service. `/opt/ethos-nas` is a **file copy, not a
   git checkout**.
3. Health check: `curl -s localhost:18190/api/system/status` → HTTP 401 means "up".
4. Run the relevant tests against `ETHOS_TEST_BASE=http://localhost:18190` — targeted files first,
   then `run_tests.py --filter`; Playwright UI tests against the VM.
5. Report: which tests ran, results, and any VM caveat hit. Only when green: push and cut the release.

## Pitfalls

- Never combine `<<< "$PW"` with a heredoc in the guest — the heredoc wins and sudo eats the script.
- Feed the sudo password as stdin's **first** line, then the script body.
- Port forwards are constrained to `(18190, 18194)`; a recreated VM must keep them.
- Install packages one at a time; parallel installs exhaust guest RAM and Docker disk.
- Restore the baseline snapshot *between* batches, not in the middle of one.
- The production service on `:9000` is never restarted by the agent; the VM service is
  pre-authorized.

## Verification

- Targeted tests and the fast suite pass inside the VM, Playwright green where UI changed.
- `GET :18190/api/system/status` healthy after the sync, logs free of new `ERROR` records.
- Report names the tests run, the VM revision synced, and anything skipped.
