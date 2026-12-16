---
name: verify-changes
description: "Run the pre-commit gate before commit/push or when CI fails. Covers compile, import smoke, ruff, boundaries, logging rule, JS syntax, and the relevant tests."
argument-hint: "What changed? (backend area, frontend app, or 'everything')"
---

# Verify changes

Run top to bottom, stop at the first failure. Steps 1–3 mirror `.github/workflows/ci.yml`; CI does
not run the test suite.

## 1. Static checks
```bash
# backend/data is runtime state (service-user owned on a server) — exclude it
.venv/bin/python -m compileall -q backend -x '^backend/data'
.venv/bin/python -c "import backend.main; print('import OK')"
ruff check backend tests
```

## 2. Project-specific guards
```bash
.venv/bin/python scripts/check_boundaries.py   # services must not import routers; no json.dump in routers
.venv/bin/python scripts/check_logging.py      # no unexplained `except ...: pass`
.venv/bin/python scripts/check_test_portability.py  # no new host-only test patterns
```
`check_test_portability.py` uses `scripts/test_portability_baseline.txt`; only add a baseline entry
after fixing the finding or consciously accepting it. `--strict` shows every finding, including
known ones.

## 3. Frontend syntax
```bash
fail=0
while IFS= read -r f; do
  node --check "$f" || { echo "syntax error: $f"; fail=1; }
done < <(find frontend/static -name '*.js' -not -path '*/vendor/*')
exit $fail
```

## 4. Tests
Needs `ETHOS_TEST_PASSWORD` (never hardcoded, never in argv — use `sshpass -e`, env file, or the QA
VM helper). Prefer the targeted subset derived from the diff, then one final QA VM gate per ticket.

**Local = iteration, VM = gate.** A local `run_tests.py` instance is a fast pre-check and is never
gate evidence; every runtime change needs the QA VM gate before push/release. System-level changes
(PAM/auth, service user/ACL, systemd, root helpers/sudoers, host deps/packages/docker,
firewall/network) are VM-only — never exercise them against host paths. Docs-only/CI-only changes
skip the VM. Tiers and the category list: `docs/development-flow.md` §4.

```bash
./scripts/qa-vm-run.sh --changed --print-filters   # review derived filters first
./scripts/qa-vm-run.sh --wip --changed             # targeted on QA VM (Python/UI changes)
./scripts/qa-vm-run.sh                             # full suite only as final gate
./scripts/qa-vm-ctl.sh status                      # health first; :18190 401/200 is up
```

Rules: targeted first, full suite once per ticket; APP_VERSION must match for shipped runtime
changes; `--no-restart` only for host-only tests; no `sleep` polling, no `| tail` masking exit
codes, no `sshpass -p`; keep one QA evidence record (command/log/triage) in the ticket comment.

| Changed area | Run |
|---|---|
| Stores / services | `tests/test_stores.py`, `tests/test_store_migrations.py`, `tests/test_services.py` |
| Auth / security / paths | `tests/test_security_invariants.py`, `tests/test_logging_convention.py` |
| Any router | `tests/test_router_smoke.py`, matching `tests/test_<feature>.py` |
| Frontend escaping/UI | `tests/test_frontend_escaping.py`, `tests/test_a11y.py`, `tests/test_ui_states.py`, matching app test |
| Packages / catalog | `scripts/ethos-qa static --repo ~/apps/compose/ethos-packages --live`, `tests/test_packages_qa_ui.py`, `scripts/ethos-pack lint\|verify` |
| A feature | `tests/test_<feature>.py` (Playwright, host-side against QA VM) |
| Scripts / tooling / skills | `tests/test_tooling_scripts.py`, `tests/test_skills_index.py` |
| Everything | `./scripts/qa-vm-run.sh` (full suite once, final gate) |

Local pre-check (iteration only, not gate evidence; run as `marcin`, not the `ethos-nas` service user):

```bash
ETHOS_TEST_PASSWORD=... .venv/bin/python run_tests.py --filter <area>
```

Full-suite evidence: a green CI job is **not** a green suite. For a QA gate run the suite against the
QA VM (`qa-vm` skill) and triage the **per-check** output — `[FAIL]`/`[ABORT]` lines, not the file
summary. `run_tests.py` trusts the exit code, and a test that `return`s after an abort exits 0:
`tests/test_gallery.py` was reported PASS while printing `[FAIL] A1 GET /config — HTTP 401` and
`[ABORT]` (2026-12-14). Save the log and run `scripts/triage_suite.py /tmp/suite.log` — it flags
false PASSes, classifies known VM-only classes and exits 1 on anything unexplained. Rerun each
failed file alone before blaming the change.

## 5. Runtime checks
`curl -sf http://localhost:9000/api/system/status` → 401 = up. If a backend change needs a restart, ask the user to use Settings → Restart; never restart the service yourself. Do not run the full suite per edit: targeted tests first, full QA VM gate once when the ticket is ready (with `APP_VERSION` match and triage evidence).

## 6. Pre-commit hygiene
`git status --short` / `git diff --stat`: no `.test_token`, credentials, tokens, or `backend/data/` files staged; no unrelated churn.

## Pitfalls (learned the hard way)

- `run_tests.py` refuses to start without `ETHOS_TEST_PASSWORD`; standalone test files that call
  `_require_test_password()` likewise exit immediately — that is a missing env, not a red test.
- Before reusing a test/dev port, check who holds it: `ss -ltnp | grep ':8099'` and kill by the
  **pid** shown. Never `pkill -f <pattern>` — the ssh command line that carries the pattern matches
  it and the shell kills itself (exit 255).
- `tests/test_app_shell_ui.py` can fail with `[FAIL] systemd opens — window did not appear`; this is
  a pre-existing failure on clean HEAD (Playwright app-shell timing), unrelated to your change —
  verify on HEAD (`git stash` → run → `git stash pop`) before blaming your diff.
- A parallel pi session may share this working tree: `git status --short` may show files you never
  touched (and my change may be reformat-only in someone else's files). Do not reformat or revert
  unrelated files; commit only paths you changed.
- Formatting-only edits are still worth checking: `git diff -w --stat` and AST comparison
  (`ast.dump(ast.parse(...))` for Python) prove no semantic change.
- Playwright `wait_for_function` with a string dies under the app CSP:
  `EvalError: … 'unsafe-eval' is not an allowed source`. Poll with `page.evaluate("() => …")`
  or assert with a locator instead.
- Against `ETHOS_TEST_BASE` authenticate through `POST /api/auth/login`; a JWT minted from the local
  `settings.JWT_SECRET` is rejected by the VM (different secret) and looks like a server 401.
- Host `/tmp` fixtures are invisible to a VM-backed server; use `tests/fixture_remote.py` or create
  fixtures inside the guest.

## Stop conditions

Stop and report with the exact blocker instead of looping when work is partial/blocked, there is a
conflicting dirty worktree you didn't touch, a destructive/irreversible change or production restart
is needed, a decision is missing, or the QA VM is unhealthy after recovery. Leave the ticket
`in-progress` with a `Remaining:` comment so a fresh session can resume via `tickets resume`.

## Done when
Every check above is green — or the failures are explicitly reported with the exact command and
output; one QA evidence record is posted on the ticket. Never report a change as done while
suppressing a failing guard.
