---
name: add-test
description: "Write or fix a test in tests/. Use for regression, API, security, or Playwright coverage; covers ETHOS_TEST_PASSWORD, isolated instances, cleanup, CI registration."
argument-hint: "What behavior should the test cover?"
---

# Add a test

## Repository test rules
- Tests are **standalone scripts** in `tests/test_*.py`, each with `main() -> int` and
  `sys.exit(main())`. They are not pytest classes.
- `run_tests.py` starts **one** shared isolated instance and requires `ETHOS_TEST_PASSWORD`.
- `python a.py b.py` executes only `a.py` — run one file per process (CI does this).
- Tests may **never** default to `backend/data/`. Use a temp `ETHOS_DATA_DIR`, or hit a
  throwaway instance via `ETHOS_TEST_BASE`.
- Credentials are never committed: resolve them through `_require_test_password()`.
- `main()` must `return 1` on **every** early abort — a bare `return` after `[ABORT]` exits 0 and
  `run_tests.py` reports the file as PASS. Check the abort path with
  `python tests/test_x.py; echo $?`.
- Against `ETHOS_TEST_BASE` authenticate through `POST /api/auth/login` (`ETHOS_TEST_USER` +
  `ETHOS_TEST_PASSWORD`). A JWT minted from the local `settings.JWT_SECRET` is valid only for an
  instance the test started itself with a known `ETHOS_JWT_SECRET`; on the VM it is a 401.

## Choose the style

| Style | Use for | Copy from |
|---|---|---|
| Pure unit (no server) | stores, services, parsers, migrations | `tests/test_stores.py` |
| API/security with own instance | auth, scoping, close codes, invariants | `tests/test_security_invariants.py`, `tests/test_router_smoke.py` |
| Playwright UI | window/app flows, focus, rendering | `tests/test_backup_ui.py`, `tests/test_desktop_trash_ui.py` |

## Procedure

### 1. Skeleton (API/security style)
```python
import os, sys

def _require_test_password() -> str:
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw

def main() -> int:
    ...  # print [PASS]/[FAIL] per check, return 1 on failure
    return 0

if __name__ == "__main__":
    sys.exit(main())
```

### 2. Boot isolation
- Prefer booting the app in-process or as a subprocess on a free port with
  `tempfile.mkdtemp()` as `ETHOS_DATA_DIR` and a test-only `ETHOS_JWT_SECRET`
  (copy the helper from `test_security_invariants.py`).
- For UI tests, `BASE = os.getenv("ETHOS_TEST_BASE", "http://localhost:9000")`.
- Guard destructive tests: skip or refuse when `ETHOS_TEST_BASE` points at production.
- When `ETHOS_TEST_BASE` points at the VM, host `/tmp` fixtures are invisible to the server. Use
  `from fixture_remote import RemoteFixtures` (see `tests/test_editor.py`) or create fixtures inside
  the guest; the plain `service_readable_tmpdir()` helper only works for a local instance. Full
  procedure and fix matrix: skill `test-vm-portability`.
- A test that boots its own instance and logs in as a host user must **skip** in VM mode:
  `print("[SKIP] …"); return 77` when `ETHOS_TEST_BASE` is set. 77 means SKIP in `run_tests.py`;
  never fake it with `return 0`.

### 3. Make it self-cleaning and deterministic
- Delete everything the test created (notes, tasks, containers metadata, files) in a `finally`.
- Use unique names (`test_<uuid>`) so reruns do not collide.
- Assert on API responses, not on timing sleeps, wherever possible.

### 4. Run it
```bash
.venv/bin/python tests/test_<area>.py
ETHOS_TEST_PASSWORD=... .venv/bin/python run_tests.py --filter <area>
```

### 5. Register in CI
Add the file to the fast-suite list in `.github/workflows/ci.yml` **only if** it boots its own
instance or needs no authenticated live server. Tests that need the login fixture stay in
`run_tests.py`.

## Playwright: authenticated pages

A minted JWT is accepted only as a Bearer token — the cookie path rejects it (401). Inject it into
localStorage before the page script runs and open the app through the shell:

```python
# mint: HMAC-SHA256 over {"sub": "1", "username": "admin", "role": "admin", "e": 0,
#        "exp": <future>, "iat": <now>} with ETHOS_JWT_SECRET, urlsafe-b64 without padding
pg = browser.new_page()
pg.add_init_script("localStorage.setItem('token', %r)" % jwt)
pg.goto(BASE + "/")
for _ in range(200):                        # CSP has no 'unsafe-eval': no wait_for_function(str)
    if pg.evaluate("() => typeof window.openApp === 'function'"):
        break
    pg.wait_for_timeout(50)
pg.evaluate("window.openApp('terminal')")   # or openApp('<package-id>') for a native-UI package
```

- The app CSP (`script-src 'self' 'unsafe-inline' blob:`) has no `unsafe-eval`:
  `wait_for_function("…")` raises `EvalError: … 'unsafe-eval' is not an allowed source`. Poll with
  `page.evaluate("() => …")` (CDP bypasses CSP), use `tests/ui_wait.py:wait_for_js()`, or assert
  with a locator. Never add `unsafe-eval` to the app header.
- On the VM do **not** inject the self-minted JWT above — its secret differs. Log in through
  `/api/auth/login` and reuse the returned `token`.
- Login retry race: after a deliberately wrong password, wait for the error text/DOM to settle
  (~2–3 s PAM latency) before typing again — the delayed failure branch clears the password field
  and the next submit sends an empty password.

- `ETHOS_TEST_BASE` pointing at production is never allowed for mutating tests; refuse to run.
- Package UI tests need the package **installed** first from a pinned+signed source and the VM
  restarted/resynced; then `openApp('<pkg-id>')` before selecting `[data-testid=…]` or package
  classes (selectors drift — dump the DOM once).
- Simulate paste/clipboard: dispatch `ClipboardEvent('paste')` with a `DataTransfer` holding a
  `File` on the focused element; check the network call and the server-side effect, not only exit
  code. Capture-phase listeners in the app are what make it work (`addEventListener(..., true)`).
- A Playwright test that talks to an **isolated** instance must start/stop that instance itself
  (free port via `socket`, `tempfile.mkdtemp()` as `ETHOS_DATA_DIR`, `ETHOS_JWT_SECRET` set) and
  kill the child in `finally`.

## Anti-patterns
- Hardcoded password or username-specific fixtures.
- Writing to `backend/data/` or `backend/routers/users.json`.
- Depending on test execution order.
- Leaving Playwright notes/tasks/files behind.
- Asserting only on HTTP 200 while ignoring `detail` (the useful failure text).
- `return` instead of `return 1` after printing `[ABORT]` — `run_tests.py` reads the exit code and
  reports a false PASS.
- Minting a JWT from the local `settings.JWT_SECRET` when the test talks to `ETHOS_TEST_BASE`.
- `wait_for_function` with a string under the app CSP.
- `return 0` after printing `[SKIP]` — skips must exit 77 so the runner reports SKIP, not PASS.

## Done when
The test fails on the bug (verify by reverting locally or reasoning about the assertion), passes
on the fix, cleans up, and runs both standalone and through `run_tests.py --filter`. The abort path
exits non-zero (`echo $?` after a forced failure), and a VM-backed run authenticates by login.
