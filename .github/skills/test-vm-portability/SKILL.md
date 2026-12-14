---
name: test-vm-portability
description: "Make an EthOS test pass both locally and against the QA VM (ETHOS_TEST_BASE). Use for VM-only failures: host /tmp fixture paths, 4004 terminal cwd, self-spawn 401, CSP unsafe-eval wait_for_function, stale module constants, or when auditing tests for remote portability."
argument-hint: "Which test file fails against ETHOS_TEST_BASE?"
---

# Port a test to the QA VM

A test that passes locally but fails against `ETHOS_TEST_BASE=http://localhost:18190` is usually
testing the **host**, not the product. This skill is the audit-and-fix procedure; `add-test` covers
writing a new test and `qa-vm` covers running the gate.

## When to use

- `run_tests.py` is green locally but the same file fails on the VM.
- A failure names a host path (`/tmp/ethos-…`) the guest cannot see.
- Playwright raises `EvalError: … 'unsafe-eval' is not an allowed source of script`.
- A test starts its own uvicorn instance and logs in as the host user.
- You are about to add a test that needs files, git repos, archives or a cwd.

Run the static audit before editing — it encodes the rules below and fails on a new occurrence:

```bash
.venv/bin/python scripts/check_test_portability.py            # new findings only
.venv/bin/python scripts/check_test_portability.py --strict   # everything (audit mode)
```

Rules: `TP001` string `wait_for_function`, `TP002` self-spawn + PAM login without `ETHOS_TEST_BASE`
and `return 77`, `TP003` local-secret JWT in a remote-capable test, `TP004` `/tmp/` path sent to
HTTP, `TP005` stale `INDEX_DB`, `TP006` `[SKIP]` + `return 0`. Existing occurrences are in
`scripts/test_portability_baseline.txt`, keyed by `path:RULE:source-fingerprint` — a new expression
in an already-baselined file is still reported. After fixing, run
`scripts/check_test_portability.py --update-baseline`, and never add a line without a reason.

## 1. Classify before editing

Run the file alone against the VM and read its checks, not just the exit code:

```bash
set -a; . ~/.config/ethos/test-password.env; set +a
.venv/bin/python tests/test_x.py 2>&1 | tee /tmp/test_x.log
grep -n '\[FAIL\]\|\[ABORT\]' /tmp/test_x.log
```

| Symptom | Class | Fix |
|---|---|---|
| `400/403/404`, `Path not found: /tmp/ethos-…` | host fixture | create it in the guest (step 2) |
| `ConnectionClosedError: received 4004 … Invalid working directory` | host cwd query | guest-side directory (step 2) |
| login `HTTP 401`, test starts uvicorn itself | self-spawn | skip with 77 when `ETHOS_TEST_BASE` is set (step 4) |
| `401` with a token minted from local `settings.JWT_SECRET` | secret mismatch | `POST /api/auth/login` |
| `EvalError … unsafe-eval` | CSP | poll `page.evaluate` or use a locator (step 3) |
| `PermissionError … backend/data/…` | stale constant | pass the temp path explicitly (step 5) |

Anything that matches no row is a **new** finding — rerun it and investigate before classifying.

## 2. Move fixtures into the guest

The server runs inside the VM; host `/tmp` is invisible. Dispatch every fixture operation through
one backend object, exactly like `tests/test_editor.py` does for issue #75:

- Local target → `fixture_dir.service_readable_tmpdir()` / `service_writable_tmpdir()`.
- VM target → `fixture_remote.RemoteFixtures` over SSH (`user@host:port`, password from
  `ETHOS_TEST_PASSWORD` through `SSHPASS`).
- Activation: `ETHOS_TEST_FIXTURE_SSH`, or auto-detect from the base URL. The QA VM convention is
  app `:18190`, SSH `:18191`, user `qa`.

The fixture API a test needs is small: `tmpdir`, `mkdir_p`, `write`, `write_bytes`, `append`,
`chmod`, `exists`, `isdir`, `rmtree`. A `FixtureBackend` wrapper with those methods keeps the local
and remote branches in lockstep; do not sprinkle `if remote:` through the test body.

Rules that follow from the split:

- **Never** hand a host path to the API. Every path in a request or query must be guest-side.
- Build archives in memory (`io.BytesIO` + `zipfile`) and `write_bytes` them to the guest; do not
  `zipfile.ZipFile(host_path)` and then send `host_path`.
- Assert through the API (`/api/files/stat`, listing, download) or the fixture backend
  (`exists`/`read_bytes`), not `os.path.isfile` on a guest path.
- Clean up through the same backend in `finally`.
- A terminal `cwd` must be a guest directory; `pwd` output is compared against that guest path.
- Permission-semantics tests (mode 700 denies another user) are local-only: skip them in VM mode
  with a clear message rather than weakening the assertion.

## 3. CSP-safe Playwright waits

The SPA sends `script-src 'self' 'unsafe-inline' blob:` — no `unsafe-eval`. Passing a **string** to
`page.wait_for_function()` makes Chromium compile it with `eval`:

```
EvalError: Evaluating a string as JavaScript violates the following Content Security Policy
directive ... 'unsafe-eval' is not an allowed source of script
```

Use one of these instead:

- `locator.wait_for()`, `expect(locator).to_be_visible()`, `locator.count()` — preferred.
- Poll from Python with `page.evaluate("() => …")` (CDP bypasses the CSP check). If the repository
  has `tests/ui_wait.py`, use `wait_for_js(page, expression, timeout)` to keep the loop and the
  timeout error consistent.
- `page.evaluate` for actions is fine (`window.openApp(...)`, dispatch events, read
  `localStorage`); only `wait_for_function(string)` is blocked.

Do not "fix" CSP by adding `unsafe-eval` to the app — the production header is the invariant.

## 4. Self-spawn tests: explicit skip, not false PASS

Tests that boot their own uvicorn and log in as `qa`/`$USER` cannot work against the VM: the host
user does not exist in the guest PAM. They are also redundant when `ETHOS_TEST_BASE` already points
at a running instance.

At the top of `main()`:

```python
if os.environ.get("ETHOS_TEST_BASE"):
    print("[SKIP] test_x starts its own instance and logs in as the host user; "
          "run it without ETHOS_TEST_BASE (see docs/vm-testing.md)")
    return 77
```

Contract: **77 means SKIP**. `run_tests.py` must count it as skipped, never as PASS or FAIL. If the
runner does not support 77 yet, add that first — otherwise the skip silently becomes a PASS and the
suite lies. A skip needs a reason naming the incompatibility; a bare `return 0` is forbidden.

Tests that already honor `ETHOS_TEST_BASE` for part of their checks (for example
`test_gallery_rescan_insert`) should keep those checks and only skip the self-spawn part.

## 5. Stale module constants

Tests that monkeypatch an internal constant rot silently when the constant is removed:

```python
gallery.INDEX_DB = tmp / "index.db"   # no longer exists
conn = gallery._db_connect()          # falls back to DATA_DIR → PermissionError
```

Pass the temp path through the API the module actually exposes
(`gallery._db_connect(tmp / "index.db")`). Grep the module before monkeypatching; a removed global
cannot redirect the fallback.

## 6. Verify both modes

```bash
# Local: isolated instance started by the runner, no ETHOS_TEST_BASE
.venv/bin/python run_tests.py --filter <area>

# VM: existing instance, guest fixtures over SSH
set -a; . ~/.config/ethos/test-password.env; set +a
.venv/bin/python tests/test_x.py
```

Then the full-suite triage from `qa-vm`: rerun every failed/aborted file alone, classify it, and
confirm no new unexplained regression. A file that prints `[FAIL]` and exits 0 is a **false PASS** —
fix the abort path before trusting the summary.

## Pitfalls

- `run_tests.py` starts **one** instance for all files; a self-spawn test inside that run competes
  for ports and data. Skip it, do not "make it work" by reusing the runner's instance.
- `ETHOS_TEST_BASE` is a URL; fixture SSH is a separate transport. Setting one does not configure
  the other.
- Remote fixtures are world-writable by design (`umask 000`) on the disposable guest; do not copy
  that relaxation back to local mode.
- The VM runs stale code until synced (`/api/system/version` must match the candidate
  `APP_VERSION`); a "product bug" may be an unsynced tree.
- Port forwards are constrained to `18190–18194`; SSH on `18191` can be down while the app on
  `18190` still answers.

## Done when

- The file passes standalone against a local isolated instance **and** against
  `ETHOS_TEST_BASE=http://localhost:18190`.
- No host path, host cwd or self-minted JWT reaches the guest.
- `scripts/check_test_portability.py` reports no new finding for the file.
- No string `wait_for_function` remains in the file.
- Self-spawn tests return 77 with a reason, and the runner reports SKIP separately.
- The abort path exits non-zero; `scripts/triage_suite.py` shows no new class of failure.
