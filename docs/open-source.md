# Publishing EthOS NAS (open-source release notes)

Status: in progress (see `TODO.md` P5-11).

## What is public

- The application source: `backend/`, `frontend/`, `scripts/`, `deploy/`, `setup_scripts/`, `tests/`.
- Operator documentation: `docs/*.md` (except `docs/archive/`).
- License: MIT (`LICENSE`). Third-party notices: `THIRD-PARTY.md`.

## What is deliberately kept private (the upstream archive)

- `docs/archive/**` — historical audits, incident logs and superseded plans.
  These contain personal paths and out-of-date security notes; they stay in the
  private archive repository.
- `ETHOS_LOOP_STATUS.md` — agent working state.
- `backend/data/**`, `backend/users.json`, `backend/routers/users.json`,
  `apks/**`, `.test_token`, `.env` — runtime state and credentials (gitignored;
  also absent from the public history by construction).

## Trust anchors

- The **package signing key** (`repo.key`) never enters any repository. Only the
  public half is committed (`repo.pub`, `backend/config.py: PACKAGES_DEFAULT_SOURCE_KEY`).
- The **core update index** (when the updater lands) is signed with the same
  offline key; the public half is installed to `/etc/ethos-nas/update.conf` by
  `setup_scripts/setup_service.sh`.

## Publishing procedure

The public repository was created from a **single clean commit** — the private
history (runtime data, API keys, tokens) is never published. Status: done
2026-11-15, `SyncHot/ethos-nas`, tag `v2.0.0`, MIT, secret scanning and push
protection enabled. The JWT secret was rotated on the production host
(`systemd` drop-in `10-jwt-secret.conf`) so the token that leaked into the old
history can no longer be used.

**The working checkout now points at the public repository.** `origin` is
`git@github.com:SyncHot/ethos-nas.git`; the old private repository is kept as a
read-only remote named `private-archive` (plus the local branch
`private-history-backup` at the last pre-switch commit). Day-to-day work is a
normal flow again:

```bash
git add -A && git commit -m "feat(scope): …" && git push      # CI runs on push
git tag -a v2.1.0 -m "EthOS NAS 2.1.0" && git push --follow-tags
```

There is **no snapshot step any more**. Anything that must not be public stays
out through `.gitignore` (`.opencode/`, `qa/`, `backend/data/`, `apks/`, `.env`)
— never force-add those paths.

Looking up pre-switch history:

```bash
git log private-history-backup --oneline         # local pointer
git log private-archive/master --oneline         # the archived private repo
```

### Repointing another server / checkout

Same directory, no venv or data copy needed:

```bash
git remote rename origin private-archive          # keep the old one for reference
git remote add origin git@github.com:SyncHot/ethos-nas.git
git fetch origin && git reset --hard origin/master
git clean -nd                                     # review untracked leftovers (optional)
```

`backend/data/`, `.venv/` and the systemd unit are untouched because the path
does not change; the service keeps running (only files that the public tree no
longer contains — `docs/archive/`, `ETHOS_LOOP_STATUS.md`, `.opencode/` —
disappear from the working tree).

## First-release record (what was done)

1. `git archive HEAD` from the private repo into a temporary directory.
2. `rm -rf docs/archive ETHOS_LOOP_STATUS.md`.
3. Scans: no `backend/data/`, `users.json`, `.test_token`, `.env`, `*.pyc`,
   no `/home/<user>`, no `192.168.x` LAN defaults, no private-key/token patterns.
4. `git init -b master` + one commit authored as `SyncHot
   <SyncHot@users.noreply.github.com>` (the maintainer's real address is not
   published).
5. `gh repo create ethos-nas --public --source . --remote public --push`.
6. `git tag -a v2.0.0` + push; topics added; secret scanning, push protection
   and private vulnerability reporting enabled.
7. Checkout switched: `origin` → public, old repo → `private-archive`,
   working tree reset to `origin/master`.

Remaining manual steps: branch protection on `master` (requires the `ci` check),
archiving the old private repository on GitHub, and rotating the admin API key
and PAM password.


## Checklist before the first public push

- [x] `git ls-files | grep -E '^backend/data/|users\.json$|\\.test_token|^\\.env$|\\.pyc$'` → empty
- [x] `grep -rE '/home/[a-z]+|192\.168\.[0-9]+\.' --exclude-dir=.git --exclude-dir=.venv --exclude-dir=data .` → nothing personal (2026-12-22: real `/home/marcin` paths and host LAN IPs sanitized from `docs/agent-chat.md` + `docs/audit/**` to `/home/<user>` / `192.168.x.x`; remaining grep hits are functional — service accounts (`/home/ethos-nas`, `/home/runner`, `/home/qa`, `/home/ethos-vm`), test-fixture users and product default subnets, see note below)
- [x] `gitleaks detect --source . --no-git` → clean (2026-12-22: gitleaks 8.21.2, `no leaks found`; config `.gitleaks.toml` allowlists only known test fixtures / public CDN tokens; the untracked gitignored `nohup.out` runtime log that held real JWTs was deleted as a leak)
- [x] `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `THIRD-PARTY.md`, `.env.example` present
- [x] `run_tests.py` green with a non-maintainer `ETHOS_TEST_USER` (2026-12-22, issue #344: full suite on the QA VM with `ETHOS_TEST_USER=qa` — the dedicated throwaway test account, not the maintainer's; **262/266 files passed, 4 skipped, 0 failed**, `APP_VERSION` 2.57.72 matching host and VM. First run at `63cdf25` scored 261/266 with one pre-existing guard false-positive on the gallery sub-router split (#194) — fixed in #347 / `c9bdd9a`; the re-run is fully green)
- [x] CI green on a fork-style clone (no secrets required) (2026-12-22, issue #344: fresh clone of the public GitHub repo at `c9bdd9a`, remotes removed so no credentials are reachable; backend `compileall`, import smoke (`import backend.main`), `ruff check backend tests`, `check_boundaries.py`, `check_logging.py`, `check_parity_matrix.py` and `node --check` over every non-vendor JS file all green; then the CI fast-suite step `scripts/ci_fast.sh` with the test password supplied out-of-band from the local credentials env file — `fast suite OK`, 82 sections, 0 failures)
- [x] `install.sh` runs end-to-end in a disposable Ubuntu 24.04 VM (2026-12-22, issue #345: fresh `noble-server-cloudimg-amd64.img` (sha256 verified against cloud-images.ubuntu.com) booted as a throwaway QEMU/KVM VM on the qwen4 test box with a NoCloud seed; repo cloned from the public GitHub repo at `1d88310`, `sudo bash setup_scripts/install.sh` exited 0 — Python 3.14.11 via deadsnakes, Docker 29.10.2, 317 packages configured; `ethos-nas.service` active + enabled, `GET /api/system/status` → HTTP 401 from inside the guest and through a host port forward, no `journalctl -u ethos-nas -p err` entries; VM and all seed material torn down afterwards. Note: run with host QEMU directly instead of the `vmm` package — its API attaches at most one medium per VM, so a cloud-init seed cannot accompany the system disk, and offline disk customization needs root the worker session does not have; the instance was still a fresh disposable Ubuntu 24.04 VM on qwen4, never `ethos-qa` or the NAS.)

### Sanitization note (2026-12-22, issue #342)

Sanitized: real `/home/marcin/...` paths (`docs/agent-chat.md`,
`docs/audit/ARCHITECTURE_RECOMMENDATIONS.md`, `docs/audit/ETHOS_NAS_AUDIT.md`,
`docs/audit/PERFORMANCE_FINDINGS.md`) and host LAN IPs in `docs/audit/**`
reports → generic `/home/<user>` / `192.168.x.x` placeholders.

Deliberately kept (functional, not personal): service-account paths
(`/home/ethos-nas`, `/home/runner`, `/home/qa`, `/home/ethos-vm`), test-fixture
users, product default subnets in code/docs (camera discovery, firewall), and
QA-VM infrastructure IPs in `AGENTS.md` / `scripts/qa-vm-*` / `docs/vm-testing.md`
(workflow-critical per the repo hard rules).

## Credentials to rotate regardless of the publish strategy

The private history contains an admin API key, a JWT and an old test password.
Rotate them even though the new repository excludes history:

```bash
sudo bash setup_scripts/rotate_jwt_secret.sh --apply   # new JWT secret + restart
# Settings → Security → API Key: generate a new key
# change the Linux account password if it was ever the test password
```
