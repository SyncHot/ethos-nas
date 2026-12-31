# CI pipelines — Forgejo Actions (NAS) → GitHub publish

Design for running every repository's tests/builds on the NAS Forgejo instance and pushing to
GitHub **only after a green run**. Written 2026-12-09 against Forgejo 17.0.2 (`ethos-git` package)
and runner stack `~/apps/compose/forgejo-runner`.

Current state: the runner stack exists and validates (`docker compose config -q`, config parses),
but it is **not registered yet** — see `~/apps/compose/forgejo-runner/README.md`.
Forgejo has zero repositories and Actions is enabled (default since v1.21).

## Topology

```mermaid
flowchart LR
  W[Workstation] -->|git push| F[Forgejo git.myserver.pl]
  F -->|push / PR / tag| R[forgejo-runner on NAS]
  R -->|fast gate: lint, guards, unit| G{green?}
  G -- no --> F
  G -- yes --> P[publish job]
  P -->|git push HEAD:main| GH[GitHub SyncHot/*]
  P -->|tag vX.Y.Z + gh release| GH
  GH -->|raw.githubusercontent| PKS[ethos-packages consumers]
```

- **Forgejo = canonical** (source of truth, issues, PRs, tags).
- **GitHub = downstream mirror + release host** (raw CDN for `ethos-packages`, APK/OS assets,
  public URLs). Nothing lands on GitHub without a green Forgejo run.
- GitHub Actions in the mirrored repos are redundant after cutover; keep them as a manual safety
  net (`on: workflow_dispatch`) for one release cycle, then remove.

## Decisions & constraints

1. **Gate before mirror.** One `publish` job that `needs:` every check job; it runs only for
   `push` to the default branch or `push` of a `v*` tag — never for `pull_request`.
2. **Fast-forward only.** The publish job runs `git push <url> HEAD:refs/heads/<branch>` without
   `--force`. If GitHub diverged (direct push, another machine), the job fails and the operator
   reconciles manually. No direct pushes to GitHub by convention; optionally protect the GitHub
   branch.
3. **Tested SHA = published SHA.** The publish job checks out the same commit in the same workflow
   run and pushes `HEAD`; no rebuild, no amend.
4. **Tags.** `v*` tags are pushed together with the commit and only after the same gate; the job
   verifies tag ↔ `APP_VERSION` (core) or the repo's version file before pushing.
5. **Signing keys stay offline.** CI verifies signed artifacts (`ethos-pack verify`,
   `scripts/ethos-os-release verify`); it never signs. Publishing `releases/index.json` remains a
   local step of the `release-tag-changelog` ritual.
6. **Runner is trusted infrastructure.** One runner, `capacity: 1` (4-core NAS), docker backend via
   `/var/run/docker.sock`; job containers are capped at 2 GB / 1.5 CPU / 512 PIDs and do **not** get
   the Docker socket (`container.docker_host: "-"`, `valid_volumes: []`). Workflows are arbitrary
   code — only repositories created by the admin are run (registration is disabled).
7. **Secrets** (Forgejo org/global level, never in git):
   - `GH_PUBLISH_TOKEN` — fine-grained PAT, `Contents: Read and write` on the mirrored repos only
     (dedicated token, rotatable; do not reuse the interactive `gh` token).
   - `ETHOS_TEST_PASSWORD` — for `ethos-nas` tests.
8. **`github.*` context** is a compatibility alias on Forgejo (`gitea.*` / `forgejo.*` are
   equivalent). `actions/checkout@v4` resolves through `DEFAULT_ACTIONS_URL`
   (`https://data.forgejo.org`).
9. **Job images are per repo.** The default `docker`/`ubuntu-latest` label uses
   `node:22-bookworm`; Python/.NET/Android jobs set `jobs.<id>.container.image` explicitly.
10. **GitHub raw lag.** `ethos-packages` consumers read `raw.githubusercontent.com`; the mirror
    push updates it, CDN may lag ~5 min (known behaviour).

## Repository inventory (2026-12-09)

| Repo (dir → GitHub) | Branch | Existing GitHub CI | Pipeline |
|---|---|---|---|
| `ethos-nas` → `SyncHot/ethos-nas` | `master` | `ci.yml` (fast suite) | fast gate + mirror + tag release |
| `ethos-packages` → `SyncHot/ethos-packages` | `main` | `validate.yml` | validate + mirror `main` (priority) |
| `ethos-os-release` → `SyncHot/ethos-os-release` | `main` | `checks.yml`, `build.yml` (manual) | guards + mirror; builds stay manual |
| `nas-site` → `SyncHot/ethos-nas-site` | `main` | `ci.yml` | guards + renderer tests + mirror |
| `ethos-nas-chrome-extensions` → `SyncHot/ethos-nas-chrome-extensions` | `main` | `test.yml`, `release.yml` | tests + zip artifact + tag release |
| `wawalocal.pl` → `SyncHot/warsawlocal.pl` | `master` | — | `dotnet test` + mirror |
| `wawa-events` → `SyncHot/wawa-events` | `main` | — | Android unit tests (heavy, phase 4) + APK on tag |
| `sasidu.pl` (no remote) | `master` | `ci.yml` (PostGIS+Redis) | optional; import to Forgejo, services needed |
| `ethos` → `SyncHot/ethos` | `main` | — | archived, no pipeline |
| `firecraql` (upstream fork) | `main` | upstream | not ours, no pipeline |

## Pipeline matrix (commands taken from the existing workflows)

### ethos-nas

Extract the fast-suite loop from `.github/workflows/ci.yml` into `scripts/ci_fast.sh` first, so
Forgejo and GitHub call one source of truth (same test list, one-per-process).

`.forgejo/workflows/ci.yml`:

```yaml
name: ci
on:
  push:
    branches: [master]
  pull_request:
  workflow_dispatch:

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  fast:
    runs-on: docker
    timeout-minutes: 30
    container:
      image: docker.io/library/python:3.14-bookworm
    steps:
      - uses: actions/checkout@v4
      - name: Node for the JS syntax check
        run: apt-get update -qq && apt-get install -y -qq --no-install-recommends nodejs
      - name: Dependencies
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt -r requirements-dev.txt
      - name: Static gate
        run: |
          python -m compileall -q backend
          python -c "import backend.main; print('import OK')"
          ruff check backend tests
          python scripts/pyright_gate.py
          python scripts/check_boundaries.py
          python scripts/check_logging.py
      - name: JavaScript syntax
        run: |
          fail=0
          while IFS= read -r f; do node --check "$f" || fail=1; done \
            < <(find frontend/static -name '*.js' -not -path '*/vendor/*')
          exit $fail
      - name: Fast test suite
        env:
          ETHOS_TEST_PASSWORD: ${{ secrets.ETHOS_TEST_PASSWORD }}
        run: ./scripts/ci_fast.sh

  publish:
    needs: [fast]
    if: github.event_name == 'push' && github.ref_name == 'master'
    runs-on: docker
    timeout-minutes: 10
    container:
      image: docker.io/library/debian:bookworm
    concurrency:
      group: publish-ethos-nas
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - name: Tools
        run: apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates
      - name: Push the tested commit to GitHub (fast-forward only)
        env:
          GH_PUBLISH_TOKEN: ${{ secrets.GH_PUBLISH_TOKEN }}
        run: git push "https://x-access-token:${GH_PUBLISH_TOKEN}@github.com/SyncHot/ethos-nas.git" "HEAD:refs/heads/master"
```

`scripts/pyright_gate.py` is the pyright gate (#489, epic #901) — the step is no longer
informational: pyright runs against the CI interpreter (`--pythonpath`, so a stale
`.venv/pyvenv.cfg` cannot hide third-party imports), the errors are counted per area
(`backend`, `scripts`, `tests`) and compared with `pyright-baseline.json` (308 at adoption).
Any area growing above the baseline fails the job; burn-down tickets lower the numbers in the
same commit they fix the errors (`--update`); at baseline 0 the step is fully blocking.
`tests/test_pyright_gate.py` guards the mechanism (no `continue-on-error`).

Tag release (`.forgejo/workflows/release.yml`): `on: push: tags: ['v*']` → static gate + JS
syntax check (the full fast suite already ran on the exact code SHA in PR CI before the
fast-forward merge; the release commit only bumps `APP_VERSION`/`CHANGELOG.md`/signed index) →
verify `v$(APP_VERSION from backend/config.py)` equals the tag, `CHANGELOG.md` contains the
version, and `releases/index.json` has a matching `releases[]` entry whose `git_sha_full` equals
the tag commit (historical tags stay valid when a newer release is already on `master`) → `git push <github> "refs/tags/$TAG"` → `gh release create "$TAG" --title "$TAG"
--notes-file <changelog section>` (pin the `gh` version; install in the job or download the release
tarball). Playwright stays out of the gate — nightly/manual via `run_tests.py` on the workstation.

### ethos-packages (highest priority)

`.forgejo/workflows/validate.yml`: `python:3.12-bookworm`, `pip install cryptography pyyaml`,
`python -m unittest discover -s ethos-sticky-notes/tests -v`,
`python -m unittest discover -s ethos-velvet/tests -v`,
`python .github/scripts/validate_repo.py`, then `node --input-type=module --check` for
`*/frontend/*.js`. Publish job mirrors `main` to GitHub **after** the gate — this is what makes
`raw.githubusercontent.com` valid-by-construction. CDN lag ~5 min is expected. The publish step is
idempotent: it skips when GitHub `main` already contains the commit (`git ls-remote` / ancestor
check) and only pushes when GitHub is behind.

The signed catalog itself is produced on the host, because the signing key stays offline:
`ethos-pack auto --repo ~/ethos-packages --ticket <N>` runs `build → readme → lint → sign →
verify`, commits `chore(catalog): rebuild index and README for ticket #N` and pushes `main` to
`origin` **and** the GitHub mirror (clients read
`https://raw.githubusercontent.com/SyncHot/ethos-packages/main/index.json`). The Forgejo
orchestrator runs it after every merged package ticket and retries it each cycle until it lands
(`sweep_auto_release`). A no-op run prints `catalog unchanged` and does not touch `generated_at`.

### ethos-os-release

`debian:bookworm` + `bash`, `python3`, `git`: `./scripts/checks.sh`. Mirror `main` and `v*` tags
after green. Image builds (`build.yml`: root, debootstrap, 20–30 min/arch) stay manual on the
builder host; CI never builds images.

### nas-site

Two jobs: `python:3.12-bookworm` + `pytest` → `./scripts/checks.sh`,
`python -m pytest tests/test_render.py -q`; `node:22-bookworm` → `node --check
cms/pb_migrations/*.js` + the collections-vs-renderer cross-check from `ci.yml`. Mirror `main`;
`make publish` (public site) remains manual.

### ethos-nas-chrome-extensions

`python:3.12-bookworm` → `python3 tests/test_extension.py` and `python3 package.py` (upload
`dist/*.zip` as a workflow artifact). Tag job publishes the zip to the GitHub release (replaces
`release.yml`).

### wawalocal.pl

`mcr.microsoft.com/dotnet/sdk:9.0` (pin to the `TargetFramework` of the solution) →
`dotnet test` in the backend solution. Mirror `master` → `SyncHot/warsawlocal.pl`.

### wawa-events (phase 4, heavy)

Android unit tests need the SDK (`testDebugUnitTest`), ~2 GB image and 8–10 min runs. Options:
(a) dedicated job image `eclipse-temurin:17-jdk` + Android cmdline-tools/platform/build-tools,
Gradle cache in the runner cache; (b) keep APK builds on GitHub Actions. Publish step = `gh release
upload` of the APK on `v*` tags (replaces the manual `./build.sh` upload).

### sasidu.pl (optional)

Needs `postgis/postgis:16-3.4` + Redis service containers. Confirm `services:` support on the
runner before relying on it; otherwise run the suite through an explicit compose job. Import to
Forgejo first; a GitHub mirror is optional.

## Secrets & access

| Secret | Scope | Used by |
|---|---|---|
| `GH_PUBLISH_TOKEN` | org secret; currently the existing classic `repo`-scope token — replace with a dedicated fine-grained PAT (Contents RW on the mirrored repos) | every `publish` job |
| `ETHOS_TEST_PASSWORD` | org secret, CI-only value (the throwaway instance in tests; not a real credential) | ethos-nas tests |

GitHub PAT is never printed; jobs use `x-access-token` URLs. Rotate on any exposure. Forgejo
branch protection: `master`/`main` protected, required status check = the `fast` job.

## Migration & cutover

1. Create Forgejo org `SyncHot`; **migrate** each GitHub repo (code + issues; PRs import as
   issues; tags included). Do not configure pull mirrors — Forgejo is canonical.
2. On workstations: `git remote set-url origin ssh://git@git.myserver.pl:2222/SyncHot/<repo>.git`
   and `git remote add github git@github.com:SyncHot/<repo>.git` (read-only for humans). The SSH
   key must be added once at `/-/settings/keys` (the API calls it `POST /user/keys`).
3. Land the workflows repo by repo (see phases), verify the first green run and the mirror push.
4. After two green release cycles, downgrade the GitHub workflows to `workflow_dispatch` (safety
   net), then delete them.

## Runner environment (lessons from the first runs, 2026-12-09)

- **`actions/checkout` needs both `git` and `node` inside the job container.** Debian/dotnet job
  images ship neither; without `git` the action silently downloads a tarball (no `.git`), and the
  later `git push` fails with `not a git repository`. Every publish job installs
  `git ca-certificates nodejs` in a step before checkout.
- **`HOME` and the account matter.** The isolation tests resolve a user's home through `pwd` and
  one guard refuses `/root`, so the fast suite runs as a real `runner` user
  (`useradd -u 1000 …; su -p runner -c './scripts/ci_fast.sh'`) with `HOME=/home/runner`.
- **`ffmpeg` is installed** in the gate image to mirror the GitHub runner (video tests use it when
  present).
- **No Docker socket in job containers** (by design). Docker-backed routes answer a graceful 503
  and `tests/test_router_smoke.py` accepts that only when `/var/run/docker.sock` is absent.
- Images are pinned and never auto-update (`python:3.14`, `python:3.12-bookworm`, `node:22-bookworm`,
  `debian:bookworm`, `mcr.microsoft.com/dotnet/sdk:10.0`).

## Status

Implemented 2026-12-09 and **live**: the Forgejo org `SyncHot` owns all ten repositories (history,
branches and tags pushed; `origin` switched, GitHub kept as the `github` remote), the runner
`nas` is registered with labels `docker`/`ubuntu-latest`, and org secrets are set.

Verified green on the NAS runner: `ethos-packages` (run 18, publish mirrored `main`),
`ethos-nas` (run 27: full fast suite as the non-root `runner` user + publish; GitHub `master` =
Forgejo `HEAD`), `ethos-os-release`, `nas-site`, `ethos-nas-chrome-extensions` — GitHub refs equal
the Forgejo heads. `wawalocal.pl` runs the gate but stays red on the committed tree
(`GenericDataEventAdapterTests.Fetch_Csv_MapsRowsToFeedItems`), so its publish job is correctly
skipped and GitHub keeps the previous commit.

| Repo | Files |
|---|---|
| ethos-nas | `.forgejo/workflows/ci.yml` (gate + mirror), `.forgejo/workflows/release.yml` (tag → GitHub release), `.github/workflows/ci.yml` now calls `scripts/ci_fast.sh` |
| ethos-packages | `.forgejo/workflows/validate.yml` (validate + idempotent mirror `main`); host-side `scripts/ethos-pack auto` rebuilds/signs/pushes the catalog (#906) |
| ethos-os-release | `.forgejo/workflows/checks.yml` (guards + mirror) |
| nas-site | `.forgejo/workflows/ci.yml` (guards + renderer + migrations + mirror) |
| ethos-nas-chrome-extensions | `.forgejo/workflows/test.yml`, `.forgejo/workflows/release-tag.yml` |
| wawalocal.pl | `.forgejo/workflows/ci.yml` (unit tests + mirror; integration tests need Testcontainers and stay out) |

Enabling the ethos-packages gate surfaced real drift that blocked the first green run and was
fixed in `ethos-packages`: missing icons for `aurral`, `lidarr`, `homeassistant`; the old 64 px
icon template in `jellyfin` and `plex`; and the floating `ghcr.io/home-assistant/home-assistant:stable`
tag (pinned to `2026.11.2`). All five packages got a patch bump, the README catalog and the signed
index were regenerated.

Running the full fast suite on GitHub for the first time in a while surfaced pre-existing red that
was fixed so the gate is meaningful: an unbounded `_stream_cache` (v2.52.5), missing module loggers
in eight services plus two mismatched logger names (v2.52.6), a missing `httpx` dev dependency, and
three stale guards (the `/music` per-row progressbar allowlist, the notifications store schema v3,
and the delete toast-suppression list). The `master` run at `79dd924` is green end to end.

- [x] Runner stack prepared (`~/apps/compose/forgejo-runner`, `runner:13`, validated)
- [x] Runner registered (`nas`, labels `docker`/`ubuntu-latest`, instance-level token via API)
- [x] Forgejo org `SyncHot` + 10 repos migrated (refs pushed), `origin` switched, `github` remote kept
- [x] Org secrets `GH_PUBLISH_TOKEN`, `ETHOS_TEST_PASSWORD`
- [x] ethos-nas: `scripts/ci_fast.sh` extraction + `ci.yml` + `release.yml`
- [x] ethos-packages: validate + mirror `main` (signature, hashes, icons green)
- [x] ethos-os-release, nas-site, chrome-extensions: checks + mirror
- [x] wawalocal.pl: workflow works; gate red on a pre-existing unit test — publish blocked by design
- [ ] wawa-events: Android tests + APK release (optional)
- [ ] sasidu.pl: keep the imported CI as-is; services work on the runner (optional pipeline work)
- [ ] GitHub workflows downgraded/removed after two green release cycles

## Known gaps / next steps

- Forgejo `schedule:` triggers: verify on first use; if unsupported, run nightly full suites from a
  systemd timer calling the API (`workflow_dispatch`) instead.
- Runner capacity is 1 — parallel pushes queue. Raise `runner.capacity` to 2 and job memory to 4 GB
  only if the NAS stays comfortable (14 GB total, heavy apps already running).
- `ethos-nas` branch is `master` while most repos use `main`; keep per-repo branch names.
- GitHub branch protection on the mirrored repos is a convention only; without it a stray direct
  push makes the next publish job fail loudly (by design).
- **Forgejo becomes the single source of truth** — the NAS is now a deployment dependency. Keep the
  workstation clones and the (last-green) GitHub mirror as backup, and back up the Forgejo data
  volume (`ethos-git_forgejo-data`) on the normal schedule. A failed/red publish leaves GitHub at
  the last green commit, which is the intended failure mode: nothing half-tested is deployed.
- **Mirrored pushes re-trigger the GitHub workflows** until they are downgraded to
  `workflow_dispatch`; do the downgrade per repo after its first green release cycle.
- Repos that serve consumers through `raw.githubusercontent.com` or unauthenticated release
  downloads (`ethos-nas`, `ethos-packages`, the extension) must **stay public** on GitHub even
  though Forgejo is the source.
- Runner image and label images never auto-update — bump deliberately (`runner:13`,
  `node:22-bookworm`).
