# Development flow — how a change travels through this repo

One page that ties together the files that already govern the work: `AGENTS.md` (rules),
`.github/skills/*/SKILL.md` (procedures), `.github/instructions/*.md` (Copilot editor rules),
`.github/workflows/ci.yml` + `.forgejo/workflows/ci.yml` (one gate, `scripts/ci_fast.sh`),
`docs/*.md` (specs) and `tests/test_*.py` (guards).

Status: living document. If a step here contradicts `AGENTS.md`, `AGENTS.md` wins and this file
gets fixed in the same commit.

## 0. Where each kind of truth lives

| Kind | File | Notes |
|---|---|---|
| Hard rules, architecture, invariants | `AGENTS.md` | Canonical for the agent |
| Procedures ("how to do X here") | `.github/skills/<name>/SKILL.md` | 21 skills; discovered by Pi through the `.agents/skills` symlink |
| Editor-time rules (VS Code Copilot) | `.github/instructions/*.md` | `applyTo` globs — **not** loaded by Pi, keep in sync with AGENTS.md |
| Feature specs and design | `docs/<feature>.md` | 70+ files, each one a spec + status checkboxes |
| Automated guards | `tests/test_*.py`, `scripts/check_*.py` | Enforce the invariants listed in AGENTS.md |
| Backlog | Forgejo issues (`marcin/ethos-nas`) | `TODO.md` is frozen closed-item history |

## 1. Entry: a ticket before code

- File a Forgejo issue with **Problem/Why**, **Scope in/out**, **acceptance checkboxes**,
  **File map**; label `feature` / `bug` / `task` (+ `blocked`).
- Labels double as the work dashboard: no label = backlog → `in-progress` → `qa` → closed by the
  push that implements it. A QA failure reopens `in-progress` with a comment saying what failed.
- **Resume rule:** an issue that already carries `in-progress` is where the next session starts —
  announce `wznawiam #N`, restate where it stopped (last comment, unticked boxes), continue. No new
  ticket and no unrelated task while it is open; several `in-progress` issues → most recently
  updated, or one short question; `qa` issues are closed or fixed before anything new. Only an
  explicit user override or a production hotfix may set it aside, and the deferral gets said out loud.
- Larger work also gets `docs/<feature>.md` (plan, file map, status checkboxes) — skill `feature-doc`.
- Skill `work-issue` drives the whole loop for an issue number.

## 2. Before coding: load the skill, read the spec

1. Pick the row in `AGENTS.md` → "Skills" table for the task type; read
   `.github/skills/<name>/SKILL.md` directly (that path always works, symlink or not).
2. Read the spec the rule points at (`docs/app-ui.md`, `docs/packages.md`, `docs/logs.md`, …) and the
   guard test that enforces it. Tests are the executable half of the spec.
3. If the change touches an invariant, the guard test must be extended in the same commit — a rule
   without a failing-guard update is not done.

## 3. Coding invariants (short list, details in AGENTS.md)

AuthZ (`require_admin` / `require_role`, exact `public_paths`) · `path_scope.sanitize` on every path
· child logger per module + no silent `except …: pass` · state through `json_store` · core must not
import packages and packages must not be imported by `backend/**` · host software only via
`system_requires` helpers · one notification system · sharing is view-only grants · long actions use
`core/progress.js` · app windows use `mountShell()` and the `.ui-*` design system · PWA public paths
are exact.

## 4. Verification gate

Local, fast (`git commit` runs it automatically through `.githooks/pre-commit`):

```bash
python -m compileall -q backend -x '^backend/data'
python -c "import backend.main; print('import OK')"
ruff check backend tests
python scripts/check_boundaries.py && python scripts/check_logging.py && python scripts/check_core_deps.py
node --check <changed files in frontend/static>
```

Full gate — skill `verify-changes`, mirroring `.github/workflows/ci.yml`:
the above plus the `scripts/ci_fast.sh` test list and the targeted tests for the changed area
(`run_tests.py`, `ETHOS_TEST_PASSWORD` required).

### Tiers: iteration local, QA VM gate, nightly full suite

| Tier | Where | What | When | Gate evidence? |
|---|---|---|---|---|
| **0. Static pre-commit** | Host | compileall, import smoke, ruff, boundary/logging/core-dep/test-portability guards, JS syntax (runs in `.githooks/pre-commit`) | Every edit/commit | No |
| **1. Local pre-check** | Host throwaway instance — `run_tests.py` spawns `uvicorn` on a free port with a temp `ETHOS_DATA_DIR`; `./start_server.sh` (:9001) / Playwright against that instance for UI iteration | Targeted `tests/test_*.py` by changed area | While iterating | No — never ticket evidence |
| **2. QA VM gate (level 1)** | `ethos-qa` VM — `./scripts/qa-vm-run.sh [--wip] [--filter <area> \| --changed]` syncs the tree, restarts the unit, checks `APP_VERSION`, runs tests + host-side Playwright against `:18190`, triages the log | Per ticket: `--wip --changed` selection + guard/smoke tests + Playwright UI for the touched surface | Before push/release of **any runtime change** | Yes — one evidence record (command/log/triage) per ticket |
| **3. Nightly full suite (level 2)** | Host systemd user timer (`~/.pi/agent/bin/qa-nightly`) runs the unfiltered 224-file QA VM suite; gated by the monitor toggle at `http://192.168.50.119:8090/` | Daily (~20 min); skipped when the toggle is off | Nightly — not per ticket | Log in `~/.local/state/ethos-qa/nightly-YYYY-MM-DD.log` |
| **3b. Release baseline** | User timer `ethos-qa-vm-release-sync.timer` on qwen4 runs `scripts/qa-vm-sync-release.sh`: latest signed release (`origin/master:releases/index.json`) is synced to `/opt/ethos-nas` whenever `/opt/ethos-nas/.ethos-release` differs; `--wip` runs remove the marker and the next tick restores the release | Every 2 min; no-op when already on the latest release | No — operational baseline | Journal/`systemctl --user status ethos-qa-vm-release-sync.service` |

**QA VM gate (runtime changes):** `docs/vm-testing.md`, skill `qa-vm`, ports 18190/18191.
`run_tests.py` on a free port is a local pre-check, not the gate; `./start_server.sh` (:9001) is an
optional local UI preview. Docs-only and CI-only changes skip the VM.

**Local vs VM rule.** The VM is mandatory for every runtime change, not only system-level ones: it
is the only environment matching production (real `ethos-nas` service user, PAM stack, systemd unit,
ACL'd dirs, `/opt/ethos-nas`, packages/docker). A local run as `marcin` shares the host, so
permission/PAM/auth behaviour can pass vacuously and prove nothing. Local iteration is fine for pure
app logic (routers, JSON stores, JS/escaping, layout, service logic with mocked boundaries) — use
it for fast feedback, then take the same tests through the gate.

**System-level changes are VM-only — never exercise them against host paths:**
- PAM/auth/login/multi-user: `tests/test_authz_gaps.py`, `tests/test_users_api.py`,
  `tests/test_user_isolation.py`, `tests/test_files_nonadmin_path.py`, `tests/test_shares_*.py`
- service user / permissions / ACLs: `tests/test_fixture_permissions.py`, `tests/test_path_scope*.py`,
  `tests/test_shares_acl.py`
- systemd / restart / shutdown: `tests/test_graceful_shutdown.py`, `tests/test_health_monitor.py`,
  `tests/test_startup_guard.py`, `tests/test_update_running_identity.py`
- root helpers / sudoers: `tests/test_*_helper.py` (`update`, `system_deps`, `provision`,
  `set_password`, `samba_accounts`, `user_accounts`, `os_image`, `os_update`),
  `tests/test_setup_crontab_group.py`
- host deps / packages / Docker / firewall / network: `tests/test_system_deps*.py`,
  `tests/test_packages_*.py`, `tests/test_docker_*.py`, `tests/test_firewall_access_control.py`,
  `tests/test_network.py`

Practical caveat: host `/tmp` fixtures are invisible to the guest, so fixture-path E2E tests use
`tests/fixture_remote.py`; `scripts/check_test_portability.py` guards the remaining patterns.

## 5. Commit and push

- `feat(<scope>): …` / `fix(<scope>): …` / `docs: …` / `refactor(<scope>): …`, with `(#N)` when an
  issue exists.
- Push to **both** remotes: `origin` (Forgejo) and `github` (mirror) — branches and tags included
  (skill `git-myserver`).
- Close the issue in the same push and tick the acceptance checkboxes.

## 6. Release (runtime changes only)

1. Bump `APP_VERSION` (`backend/config.py`).
2. Add the `CHANGELOG.md` section for the new version.
3. `scripts/ethos-release publish` → signed `releases/index.json` + `.sig` (offline Ed25519 key).
   Never hand-edit the index, never commit the key.
4. Commit the index separately, push it, then tag `vX.Y.Z` and push both remotes.
5. `.forgejo/workflows/release.yml` runs on the tag: same gate as `ci`, verifies tag == `APP_VERSION`
   == CHANGELOG section, then creates the GitHub release. The QA VM on qwen4 follows the latest
   signed release automatically via `ethos-qa-vm-release-sync.timer` / `scripts/qa-vm-sync-release.sh`
   (within 2 minutes; `docs/vm-testing.md` § Operational rules).
6. **The user applies the update to production** (Settings → Update, or the root helper
   `deploy/ethos-update` with its own signature check, health probe and rollback). The agent never
   restarts or installs on production.

Docs-only pushes keep the version. Skills: `release-tag-changelog` (every runtime push),
`release` (cut it now), `release-core-update` (updater changes).

## 7. Side tracks

- **Packages** (`~/apps/compose/ethos-packages`): skill `add-package`; `ethos-pack build|readme|lint|
  sign|verify`, `scripts/ethos-qa static --live`, install one package at a time.
- **Android** (`ethos-moments`, `ethos-video`): skill `release-android-apk`; bump `versionCode`,
  `./build.sh`, verify `/api/app/version?app=…`, mirror the feature in the PWA, report parity.
  `ethos-music` is retired — the phone client is the `/music` PWA.
- **Security audit**: skill `security-invariant-review` before touching auth, paths, shares or sudo.

## 8. Who may do what

| Action | Agent | User |
|---|---|---|
| Commit, push both remotes, tag, publish signed index | ✅ | — |
| Restart the QA VM service / VM | ✅ | — |
| Restart production `:9000` | ❌ (ask) | ✅ |
| Install updates on production | ❌ | ✅ (Settings → Update) |
| File/close/comments on Forgejo issues | ✅ | ✅ |

## 9. Known gaps

- `.github/instructions/*.md` are Copilot-format and invisible to Pi; `AGENTS.md` is canonical.
- The pre-commit hook covers compile/ruff/guards/JS syntax only — tests and Playwright are CI + QA VM,
  so `git commit` passing does not mean "verified".
- `TODO.md` is history; anything that looks like open work there is archival, not backlog.
