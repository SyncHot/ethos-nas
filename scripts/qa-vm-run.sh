#!/usr/bin/env bash
# QA VM runner — sync the candidate tree to the ethos-qa VM, verify the running
# APP_VERSION, run tests against ETHOS_TEST_BASE, then triage the log.
#
# Usage:
#   scripts/qa-vm-run.sh                      # sync HEAD, full suite
#   scripts/qa-vm-run.sh --filter auth        # sync HEAD, filtered subset
#   scripts/qa-vm-run.sh --wip --filter logs  # sync the working tree (WIP)
#   scripts/qa-vm-run.sh --wip --changed      # derive filters from changed files
#   scripts/qa-vm-run.sh --changed --print-filters  # show derived filters, exit
#   scripts/qa-vm-run.sh --no-sync            # test the current VM build
#   scripts/qa-vm-run.sh --no-restart --filter ui   # host-only tests, keep service
#   scripts/qa-vm-run.sh --repo ethos-packages --wip  # ethos-packages level-1 gate (#373)
#
# Options:
#   --repo NAME       gate target: ethos-nas (default) or ethos-packages (#373).
#                     ethos-packages syncs that tree to the VM and runs its full
#                     suite (validate_repo.py + unittest files), printing the same
#                     "N/M test files passed" summary the orchestrator recognizes.
#   --filter SUBSTR   pass through to run_tests.py (repeatable)
#   --changed         derive filters from changed files (working tree; latest commit if clean)
#   --print-filters   print selected filters and exit (no VM/env needed)
#   --timeout SEC     per-test timeout for run_tests.py (default: 900)
#   --wip             sync the uncommitted working tree instead of HEAD
#   --no-sync         skip sync; test whatever is currently installed on the VM
#   --no-restart      sync files/deps but do not restart ethos-nas (host-only tests)
#   --force-pip       reinstall requirements even if requirements.txt is unchanged
#   -h, --help        show this help
#
# Wedge guard (issue #341): when the VM API does not answer at startup or after
# a run, scripts/qa-vm-wedge-guard.sh probes the documented #332 wedge signature
# (VMM running + guest API 000 + SSH banner stall) and auto-restores the QA VM
# on a confirmed wedge, logging detection/recovery evidence to the run log.
#
# Credentials come from ~/.config/ethos/test-password.env (override with
# ETHOS_TEST_ENV_FILE): ETHOS_TEST_BASE, ETHOS_TEST_USER, ETHOS_TEST_PASSWORD.
# SSH defaults to the ETHOS_TEST_BASE host on port 18191 (override with
# ETHOS_TEST_SSH_HOST / ETHOS_TEST_SSH_PORT). Uses ~/.ssh/ethos-qa (or
# ETHOS_TEST_SSH_KEY) when it authenticates; otherwise sshpass -e. Secrets
# are never echoed or put in argv.
set -euo pipefail

# Prepend user-local bin to PATH so sshpass installed in ~/.local/bin is found
# in non-interactive sessions on qwen4 (issue #733).
export PATH="$HOME/.local/bin:$PATH"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

usage() {
    awk 'NR==1{next} /^set -euo pipefail$/{exit} {sub(/^# ?/, ""); print}' "$0"
}

ENV_FILE="${ETHOS_TEST_ENV_FILE:-$HOME/.config/ethos/test-password.env}"
SYNC_MODE="head" # head | wip | none
FILTERS=()
CHANGED=0
PRINT_FILTERS=0
NO_RESTART=0
FORCE_PIP=0
REPO_MODE="nas" # nas | packages (#373)
TIMEOUT="${ETHOS_QA_TIMEOUT:-900}"

while [ $# -gt 0 ]; do
    case "$1" in
    --help | -h)
        usage; exit 0
        ;;
    --wip)
        SYNC_MODE="wip"; shift
        ;;
    --no-sync)
        SYNC_MODE="none"; shift
        ;;
    --changed)
        CHANGED=1; shift
        ;;
    --print-filters)
        PRINT_FILTERS=1; shift
        ;;
    --no-restart)
        NO_RESTART=1; shift
        ;;
    --force-pip)
        FORCE_PIP=1; shift
        ;;
    --repo)
        [ $# -ge 2 ] || {
            echo "--repo needs a value" >&2; exit 2
        }
        case "$2" in
        ethos-nas) REPO_MODE="nas" ;;
        ethos-packages) REPO_MODE="packages" ;;
        *)
            echo "Unknown --repo value: $2 (ethos-nas | ethos-packages)" >&2; exit 2
            ;;
        esac
        shift 2
        ;;
    --filter)
        [ $# -ge 2 ] || {
            echo "--filter needs a value" >&2; exit 2
        }
        FILTERS+=("$2"); shift 2
        ;;
    --timeout)
        [ $# -ge 2 ] || {
            echo "--timeout needs a value" >&2; exit 2
        }
        TIMEOUT="$2"; shift 2
        ;;
    *)
        echo "Unknown option: $1 (try --help)" >&2; exit 2
        ;;
    esac
done

changed_files() {
    local files
    files="$(git diff --name-only HEAD 2>/dev/null || true)"
    files="$files"$'\n'"$(git ls-files --others --exclude-standard 2>/dev/null || true)"
    files="$(printf '%s\n' "$files" | sed '/^$/d' | sort -u)"
    if [ -z "$files" ]; then
        files="$(git diff --name-only HEAD~1 HEAD 2>/dev/null || true)"
    fi
    printf '%s\n' "$files" | sed '/^$/d' | sort -u
}

add_filter_candidate() {
    local c="$1"
    [ -n "$c" ] || return 0
    local existing
    for existing in "${FILTERS[@]}"; do
        [ "$existing" = "$c" ] && return 0
    done
    FILTERS+=("$c")
}

add_filter_if_test() {
    local c="$1"
    [ -n "$c" ] || return 0
    if [ -f "tests/test_${c}.py" ] || compgen -G "tests/test_*${c}*.py" >/dev/null 2>&1; then
        add_filter_candidate "$c"
    fi
}

derive_filters_from_changes() {
    local f base stem
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        case "$f" in
        tests/test_*.py)
            base="${f#tests/test_}"
            stem="${base%.py}"
            add_filter_candidate "$stem"
            ;;
        backend/routers/*.py | backend/services/*.py | backend/*.py)
            base="${f##*/}"
            stem="${base%.py}"
            add_filter_if_test "$stem"
            add_filter_if_test router_smoke
            add_filter_if_test security_invariants
            ;;
        frontend/sw.js)
            # Shared service worker: precache + offline boot affects every PWA.
            add_filter_candidate pwa
            add_filter_if_test frontend_escaping
            add_filter_if_test app_ui
            ;;
        frontend/static/core/*.js)
            # Shared frontend core: layout/shell/UI regressions show up in the
            # guard suites even when the changed module name has no test file.
            base="${f##*/}"
            stem="${base%.js}"
            add_filter_if_test "$stem"
            add_filter_if_test frontend_escaping
            add_filter_if_test app_ui
            add_filter_if_test mobile_shell
            add_filter_if_test window_cascade_ui
            add_filter_if_test pwa_assets
            ;;
        frontend/static/apps/*.js | frontend/static/*/*.js | frontend/static/*.js)
            base="${f##*/}"
            stem="${base%.js}"
            add_filter_if_test "$stem"
            add_filter_if_test frontend_escaping
            add_filter_if_test app_ui
            ;;
        scripts/* | .githooks/*)
            add_filter_if_test tooling_scripts
            ;;
        AGENTS.md | .github/skills/* | docs/development-flow.md)
            add_filter_if_test skills_index
            ;;
        esac
    done < <(changed_files)
}

if [ "$REPO_MODE" = "packages" ]; then
    # Issue #373: the ethos-packages gate always runs the full (small) suite on
    # the VM; ethos-nas filter derivation does not apply to package paths.
    if [ ${#FILTERS[@]} -gt 0 ] && [ "$PRINT_FILTERS" = "0" ]; then
        echo "--filter is not supported with --repo ethos-packages (the full tests/ suite runs on the VM)." >&2
        exit 2
    fi
    CHANGED=0
fi

if [ "$CHANGED" = "1" ]; then
    derive_filters_from_changes
fi

if [ "$PRINT_FILTERS" = "1" ]; then
    if [ "$REPO_MODE" = "packages" ]; then
        echo "(ethos-packages gate runs the full tests/ suite on the VM; no filters)"
    elif [ ${#FILTERS[@]} -eq 0 ]; then
        echo "(no test filters selected)"
    else
        printf '%s\n' "${FILTERS[@]}"
    fi
    exit 0
fi

if [ "$CHANGED" = "1" ] && [ ${#FILTERS[@]} -eq 0 ]; then
    echo "No test filters derived from changed files; pass --filter explicitly." >&2
    exit 2
fi

[ -r "$ENV_FILE" ] || {
    echo "Missing credentials file: $ENV_FILE" >&2; exit 1
}
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

: "${ETHOS_TEST_BASE:?ETHOS_TEST_BASE not set in $ENV_FILE}"
: "${ETHOS_TEST_USER:?ETHOS_TEST_USER not set in $ENV_FILE}"
: "${ETHOS_TEST_PASSWORD:?ETHOS_TEST_PASSWORD not set in $ENV_FILE}"
export ETHOS_TEST_BASE ETHOS_TEST_USER ETHOS_TEST_PASSWORD

BASE="${ETHOS_TEST_BASE%/}"
BASE_HOST="$(printf '%s' "$BASE" | sed -E 's#^https?://##; s#[:/].*$##')"
SSH_HOST="${ETHOS_TEST_SSH_HOST:-$BASE_HOST}"
SSH_PORT="${ETHOS_TEST_SSH_PORT:-18191}"

# Guard (issue #226): the canonical QA VM (vm-0fe778) exists only on qwen4
# 192.168.50.119. On any other host localhost/127.0.0.1 would hit a different
# VMM (e.g. the local ethos-vmm container on the NAS .215) — fail fast instead.
QA_TARGETS="$BASE $SSH_HOST"
case "$QA_TARGETS" in
*192.168.50.119*) ;;
*)
    QA_ADDRS="$(ip -4 -o addr show 2>/dev/null || true)"
    case "$QA_ADDRS" in
    *192.168.50.119/*) ;;
    *)
        case "$QA_TARGETS" in
        *localhost* | *127.0.0.1*)
            echo "qa-vm-run: this host is not 192.168.50.119 and the QA VM targets are localhost/127.0.0.1 — the QA VM (vm-0fe778) exists only on qwen4 192.168.50.119; refusing to touch a local VMM." >&2
            exit 1
            ;;
        esac
        ;;
    esac
    ;;
esac
PY="${PYTHON:-$ROOT/.venv/bin/python}"

for cmd in curl ssh scp tar; do
    command -v "$cmd" >/dev/null 2>&1 || {
        echo "Missing required command: $cmd" >&2; exit 1
    }
done
[ -x "$PY" ] || {
    echo "Python interpreter not executable: $PY" >&2; exit 1
}

SSH_KEY="${ETHOS_TEST_SSH_KEY:-$HOME/.ssh/ethos-qa}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)

# Serialize sync/restart/test runs on this host: the QA VM has 2 vCPUs and
# concurrent sessions corrupt each other's build/fixtures and slow PAM logins.
LOCK_FILE="${QA_VM_LOCK_FILE:-/tmp/ethos-qa-vm.lock}"
LOCK_ACQUIRED=0
if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE" || {
        echo "Cannot open QA VM lock: $LOCK_FILE" >&2; exit 1
    }
    if ! flock -n 9; then
        echo "== Another QA VM run holds $LOCK_FILE; waiting ..."
        flock 9 || {
            echo "Could not acquire QA VM lock: $LOCK_FILE" >&2; exit 1
        }
    fi
    LOCK_ACQUIRED=1
else
    echo "WARNING: flock not found; QA VM runs are not serialized." >&2
fi

# Issue #341: wedge guard wrapper. qa-vm-ctl.sh restore takes the same QA VM
# lock this script holds, so release it for the duration of a guard run to
# avoid deadlocking the child on our own lock (and re-acquire afterwards).
WEDGE_GUARD="$ROOT/scripts/qa-vm-wedge-guard.sh"
run_wedge_guard() {
    local rc=0
    if [ "$LOCK_ACQUIRED" = "1" ] && command -v flock >/dev/null 2>&1; then
        flock -u 9 || true
    fi
    "$WEDGE_GUARD" "$@" --log "$LOG" || rc=$?
    if [ "$LOCK_ACQUIRED" = "1" ] && command -v flock >/dev/null 2>&1; then
        flock 9 || {
            echo "Could not re-acquire QA VM lock: $LOCK_FILE" >&2; exit 1
        }
    fi
    return "$rc"
}
HOST_LOAD="$(awk '{print $1}' /proc/loadavg 2>/dev/null || echo 0)"
HOST_CPUS="$(nproc 2>/dev/null || echo 1)"
if awk -v l="$HOST_LOAD" -v c="$HOST_CPUS" 'BEGIN { exit !(l > c) }'; then
    echo "WARNING: host load ${HOST_LOAD} exceeds ${HOST_CPUS} CPUs; QA VM/PAM/Playwright timings may be slow." >&2
fi
USE_SSH_KEY=0
SSH_PREFLIGHT=()
if [ -f "$SSH_KEY" ]; then
    if ssh "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5 \
        -p "$SSH_PORT" "$ETHOS_TEST_USER@$SSH_HOST" true >/dev/null 2>&1; then
        USE_SSH_KEY=1
    fi
fi
if [ "$USE_SSH_KEY" = "0" ]; then
    command -v sshpass >/dev/null 2>&1 || {
        echo "No usable SSH key ($SSH_KEY) and sshpass is missing." >&2; exit 1
    }
    export SSHPASS="$ETHOS_TEST_PASSWORD"
fi

POLL_SECONDS="${QA_VM_POLL_INTERVAL:-5}"
API_WAIT="${QA_VM_API_WAIT:-180}"
LOG="${QA_VM_LOG:-/tmp/qa-vm-suite-$(date +%Y%m%d-%H%M%S).log}"

health_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$BASE/api/system/status" || true
}

is_healthy() {
    local code
    code="$(health_code)"
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

wait_healthy() {
    local elapsed=0 remaining
    while ! is_healthy; do
        remaining=$((API_WAIT - elapsed))
        if [ "$remaining" -le 0 ]; then
            return 1
        fi
        [ "$remaining" -gt "$POLL_SECONDS" ] && remaining="$POLL_SECONDS"
        echo "   ... API not ready at $BASE (HTTP $(health_code)); checking again in ${remaining}s ..."
        sleep "$remaining"
        elapsed=$((elapsed + remaining))
    done
    return 0
}

# The ethos-nas API health probe is ethos-nas-specific; the packages gate only
# needs SSH (issue #373).
if [ "$REPO_MODE" = "nas" ] && ! wait_healthy; then
    # Issue #341: the VM may be wedged (inbound SLIRP stall, docs/vm-testing.md
    # § "Inbound network-path failure") instead of merely booting — probe the
    # documented signature and auto-restore once before giving up.
    echo "== VM API not answering — probing wedge signature ..." >&2
    wedge_rc=0
    run_wedge_guard check || wedge_rc=$?
    if [ "$wedge_rc" = "3" ]; then
        echo "== Wedge signature detected — auto-restoring the QA VM ..." >&2
        if run_wedge_guard guard; then
            echo "== Recovered; waiting for the API again ..." >&2
            if ! wait_healthy; then
                echo "QA VM did not come back after wedge recovery (HTTP $(health_code))." >&2
                exit 1
            fi
        else
            echo "Wedge guard could not recover the QA VM — run ./scripts/qa-vm-ctl.sh status." >&2
            exit 1
        fi
    else
        echo "QA VM is not answering at $BASE after ${API_WAIT}s (HTTP $(health_code)). Start it via VMM http://127.0.0.1:8095." >&2
        exit 1
    fi
fi

ssh_qa() {
    if [ "$USE_SSH_KEY" = "1" ]; then
        ssh "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
            -p "$SSH_PORT" "$ETHOS_TEST_USER@$SSH_HOST" "$@"
    else
        sshpass -e ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" "$ETHOS_TEST_USER@$SSH_HOST" "$@"
    fi
}
scp_qa() {
    if [ "$USE_SSH_KEY" = "1" ]; then
        scp "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
            -P "$SSH_PORT" "$@"
    else
        sshpass -e scp "${SSH_OPTS[@]}" -P "$SSH_PORT" "$@"
    fi
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# Issue #373: ethos-packages level-1 gate. Syncs the ethos-packages tree to the
# VM (~/ethos-packages, user qa — no root needed), runs validate_repo.py plus
# every repo test_*.py file on the VM (each executed directly from its own
# directory — the packages suite mixes unittest and script-style checks), and
# prints the same "N/M test files passed" summary run_tests.py emits, so the
# orchestrator's evidence detection recognizes it unchanged.
# Two files are excluded from the VM run (each documented inline below):
# tests/test_compat.py (needs the full .git history) and vmm/tests/test_edit.py
# (hardcodes vcpu=4; the QA VM has 2 vCPUs). A single retry absorbs the
# intermittent guest-load flakes (e.g. velvet localhost broken pipe).
run_packages_gate() {
    local pkgs_root="${ETHOS_PACKAGES_REPO:-$ROOT/../ethos-packages}"
    if [ ! -d "$pkgs_root/.git" ]; then
        echo "ethos-packages repo not found at $pkgs_root (set ETHOS_PACKAGES_REPO)." >&2
        return 1
    fi
    LOG="${QA_VM_LOG:-/tmp/qa-vm-packages-$(date +%Y%m%d-%H%M%S).log}"

    if [ "$SYNC_MODE" != "none" ]; then
        local tgz="ethos-packages-sync-$$.tar.gz"
        if [ "$SYNC_MODE" = "wip" ]; then
            echo "== Packing ethos-packages working tree (WIP) for sync ..."
            tar -C "$pkgs_root" --exclude='./.git' --exclude='./.venv' \
                --exclude='__pycache__' --exclude='./.pytest_cache' \
                --exclude='./node_modules' --exclude='./nohup.out' \
                -czf "$TMP_DIR/$tgz" .
        else
            echo "== Packing ethos-packages HEAD for sync ..."
            git -C "$pkgs_root" archive --format=tar.gz -o "$TMP_DIR/$tgz" HEAD
        fi
        echo "== Uploading ethos-packages to $ETHOS_TEST_USER@$SSH_HOST:$SSH_PORT ..."
        scp_qa "$TMP_DIR/$tgz" "$ETHOS_TEST_USER@$SSH_HOST:/tmp/$tgz"
        echo "== Installing on VM at ~/ethos-packages (user $ETHOS_TEST_USER, no root) ..."
        ssh_qa "set -e; rm -rf \"\$HOME/ethos-packages\"; mkdir -p \"\$HOME/ethos-packages\"; tar -xzf /tmp/$tgz -C \"\$HOME/ethos-packages\"; rm -f /tmp/$tgz"
    else
        if ! ssh_qa 'test -d "$HOME/ethos-packages/tests"'; then
            echo "--no-sync: ~/ethos-packages is not present on the VM; run a sync first." >&2
            return 1
        fi
    fi

    echo "== Running ethos-packages tests on the VM (log: $LOG) ..."
    # ethos-packages#214: node-dependent behavioral/XSS tests (e.g.
    # tests/test_video_metadata_escape.py) silently skip when node is missing
    # on the guest. Provisioning installs it (qa-vm-ctl.sh setup); if it is
    # still absent here, say so loudly instead of letting security tests skip
    # unnoticed in the level-1 gate.
    if ! ssh_qa 'command -v node >/dev/null 2>&1'; then
        echo "NOTICE: node is missing on the QA VM — node-dependent behavioral/XSS" >&2
        echo "NOTICE: tests (e.g. test_video_metadata_escape.py) will SKIP in this run." >&2
        echo "NOTICE: fix with: scripts/qa-vm-ctl.sh setup (installs nodejs)." >&2
    fi
    set +e
    ssh_qa 'bash -s' <<'REMOTE' 2>&1 | tee "$LOG"
set -u
cd "$HOME/ethos-packages" || {
    echo "ERROR: ~/ethos-packages missing on the VM" >&2; exit 1
}
PYBIN=/opt/ethos-nas/.venv/bin/python
[ -x "$PYBIN" ] || PYBIN=python3
rc=0

echo "== validate_repo.py (signed repository integrity) ..."
if "$PYBIN" .github/scripts/validate_repo.py; then
    echo "validate_repo: OK"
else
    echo "validate_repo: FAILED" >&2
    rc=1
fi

run_file() {
    # The packages suite mixes two test styles; each runs the way its own
    # docs/CI invoke it (#373):
    #   unittest-style → discovery from the repo root (repo CI does this for
    #     the package suites; e.g. ethos-velvet's docstring);
    #   script-style   → executed directly from the file's own directory
    #     (e.g. ethos-vpn: "python3 tests/test_vpn.py").
    local f="$1" dir base
    dir="$(dirname "$f")"
    base="$(basename "$f")"
    if grep -qE '^(import unittest|from unittest)' "$f"; then
        (timeout 300 "$PYBIN" -m unittest discover -s "${dir#./}" -p "$base") 2>&1
    else
        (cd "$dir" && timeout 300 "$PYBIN" "$base") 2>&1
    fi
}

total=0
passed=0
skipped=0
failed=""
while IFS= read -r f; do
    case "$f" in
    ./tests/test_compat.py)
        # Needs the full .git history (resolve_ref/rev-parse); the sync never
        # ships .git. Host pre-check: python3 tests/test_compat.py (#373).
        continue
        ;;
    ./vmm/tests/test_edit.py)
        # Asks the engine for vcpu=4, but the engine caps vcpu at
        # min(MAX_VCPU, os.cpu_count()) and the QA VM has 2 vCPUs — a
        # deterministic environment failure, not a code regression (#373).
        # Passes on >=4-core hosts; run it there as a pre-check.
        continue
        ;;
    esac
    total=$((total + 1))
    frc=0
    out="$(run_file "$f")" || {
        # One retry: the 2-vCPU guest under load intermittently flakes
        # localhost HTTP tests (ethos-velvet broken pipe, #373).
        echo "== retrying $f after failure ..." >&2
        out="$(run_file "$f")" || frc=$?
    }
    if [ "$frc" -eq 0 ]; then
        passed=$((passed + 1))
        s="$(printf '%s\n' "$out" | sed -n 's/^OK (skipped=\([0-9]*\)).*/\1/p' | head -n 1)"
        [ -n "$s" ] && skipped=$((skipped + s))
    else
        failed="$failed $f"
        printf '%s\n' "$out" | tail -n 25
        echo "^^ FAIL: $f" >&2
    fi
done < <(find . -path ./.git -prune -o -name 'test_*.py' -print | grep -v __pycache__ | sort)

if [ -n "$failed" ]; then
    echo "FAILED test files:$failed" >&2
    rc=1
fi
if [ "$skipped" -gt 0 ]; then
    echo "$passed/$total test files passed, $skipped skipped"
else
    echo "$passed/$total test files passed"
fi
exit "$rc"
REMOTE
    packages_rc=${PIPESTATUS[0]}
    set -e
    echo "== Log: $LOG"
    if [ "$packages_rc" -ne 0 ]; then
        echo "ethos-packages QA gate failed (rc=$packages_rc)." >&2
        return "$packages_rc"
    fi

    # Issue #216: host-side browser smoke for the highest-risk package frontend
    # (ethos-photos). The VM guest has no Playwright/Chromium, so the smoke runs
    # from the host against an isolated EthOS instance booted from this repo's
    # ethos-nas checkout (temp data dir, seeded store — deterministic, no
    # production state). It skips itself when Playwright or the checkout is
    # missing; a real failure here fails the gate.
    local smoke="$pkgs_root/tests/test_photos_browser_smoke.py"
    if [ -f "$smoke" ]; then
        echo "== Browser smoke (host): ethos-photos native UI ..."
        if ! ETHOS_NAS_REPO="$ROOT" "$PY" "$smoke"; then
            echo "ethos-photos browser smoke FAILED." >&2
            return 1
        fi
    fi
    return 0
}

if [ "$REPO_MODE" = "packages" ]; then
    run_packages_gate || exit $?
    exit 0
fi

if [ "$SYNC_MODE" != "none" ]; then
    TGZ="ethos-sync-$$.tar.gz"
    if [ "$SYNC_MODE" = "wip" ]; then
        echo "== Packing working tree (WIP) for sync ..."
        # backend/users.json + backend/routers/users.json are legacy runtime stores
        # (users_store._LEGACY_PATHS). They are untracked host leftovers; shipping them
        # makes the VM migrate a stale store on every sync (ghost admin blocks the
        # qa-admin first-boot seed) — exclude them like ./backend/data.
        tar --exclude='./.venv' --exclude='./backend/data' --exclude='./node_modules' \
            --exclude='./backend/users.json' --exclude='./backend/routers/users.json' \
            --exclude='./.git' --exclude='__pycache__' --exclude='./.pytest_cache' \
            --exclude='./nohup.out' -czf "$TMP_DIR/$TGZ" .
    else
        echo "== Packing HEAD for sync ..."
        git archive --format=tar.gz -o "$TMP_DIR/$TGZ" HEAD
    fi

    echo "== Uploading to $ETHOS_TEST_USER@$SSH_HOST:$SSH_PORT ..."
    scp_qa "$TMP_DIR/$TGZ" "$ETHOS_TEST_USER@$SSH_HOST:/tmp/$TGZ"

    REQ_HASH="$(sha256sum requirements.txt | awk '{print $1}')"
    echo "== Installing on VM (pip skipped if requirements unchanged; restart=$([ "$NO_RESTART" = 1 ] && echo no || echo yes)) ..."
    # Password must be stdin's first line; the rest is the root script for bash -s.
    {
        printf '%s\n' "$ETHOS_TEST_PASSWORD"
        cat <<EOF
set -euo pipefail
cd /opt/ethos-nas
find . -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} +
tar -xzf /tmp/$TGZ -C /opt/ethos-nas
rm -f /tmp/$TGZ
chown -R ethos-nas:ethos-nas /opt/ethos-nas
REQ_STAMP=/opt/ethos-nas/.venv/.ethos-requirements.sha256
if [ "$FORCE_PIP" = "1" ] || [ "\$(cat "\$REQ_STAMP" 2>/dev/null || true)" != "$REQ_HASH" ]; then
  runuser -u ethos-nas -- /opt/ethos-nas/.venv/bin/pip install -q -r requirements.txt
  printf '%s\n' "$REQ_HASH" > "\$REQ_STAMP"
  chown ethos-nas:ethos-nas "\$REQ_STAMP"
else
  echo "== requirements.txt unchanged; skipping pip install"
fi
if [ "$NO_RESTART" = "1" ]; then
  echo "== --no-restart: skipping systemctl restart ethos-nas"
else
  # QA fixtures are cross-user (qa creates them, ethos-nas edits them); UMask=000
  # keeps service-created git/file fixtures writable/removable by the test user.
  mkdir -p /etc/systemd/system/ethos-nas.service.d
  printf '[Service]\\nUMask=000\\n' > /etc/systemd/system/ethos-nas.service.d/override.conf
  systemctl daemon-reload
  systemctl restart ethos-nas
fi
EOF
    } | ssh_qa 'sudo -S -p "" bash -s'

    if [ "$NO_RESTART" = "1" ]; then
        echo "== --no-restart: skipping API wait (service left running old code)"
    else
        echo "== Waiting up to ${API_WAIT}s for the VM API (poll every ${POLL_SECONDS}s) ..."
        if ! wait_healthy; then
            echo "VM API did not come back at $BASE after ${API_WAIT}s (check ./scripts/qa-vm-ctl.sh status; host load ${HOST_LOAD}/${HOST_CPUS})." >&2
            exit 1
        fi
    fi
fi

LOCAL_VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' backend/config.py | head -1)"
[ -n "$LOCAL_VERSION" ] || {
    echo "Could not read APP_VERSION from backend/config.py" >&2; exit 1
}

remote_version() {
    "$PY" - <<'PY'
import json, os, urllib.request

base = os.environ["ETHOS_TEST_BASE"].rstrip("/")

def request(path, data=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        base + path, data=body, headers=headers,
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)

token = request("/api/auth/login", {
    "username": os.environ["ETHOS_TEST_USER"],
    "password": os.environ["ETHOS_TEST_PASSWORD"],
})["token"]
print(request("/api/system/version", token=token).get("version", ""))
PY
}

REMOTE_VERSION=""
VERSION_WAIT="$API_WAIT"
if [ "$SYNC_MODE" = "none" ] || [ "$NO_RESTART" = "1" ]; then
    VERSION_WAIT=15
fi
elapsed=0
while :; do
    REMOTE_VERSION="$(remote_version 2>/dev/null || true)"
    [ "$REMOTE_VERSION" = "$LOCAL_VERSION" ] && break
    remaining=$((VERSION_WAIT - elapsed))
    [ "$remaining" -le 0 ] && break
    delay=$([ "$remaining" -gt "$POLL_SECONDS" ] && echo "$POLL_SECONDS" || echo "$remaining")
    echo "   ... VM version not ready yet (got ${REMOTE_VERSION:-unknown}, expected $LOCAL_VERSION); checking again in ${delay}s ..."
    sleep "$delay"
    elapsed=$((elapsed + delay))
done

echo "== APP_VERSION: local=$LOCAL_VERSION vm=${REMOTE_VERSION:-unknown}"
if [ "$SYNC_MODE" = "none" ]; then
    if [ "$REMOTE_VERSION" != "$LOCAL_VERSION" ]; then
        echo "WARNING: VM build differs from local APP_VERSION (--no-sync)." >&2
    fi
elif [ "$NO_RESTART" = "1" ]; then
    if [ "$REMOTE_VERSION" != "$LOCAL_VERSION" ]; then
        echo "WARNING: VM version differs from local (--no-restart; use for host-only tests)." >&2
    fi
elif [ "$REMOTE_VERSION" != "$LOCAL_VERSION" ]; then
    echo "ERROR: VM reports '${REMOTE_VERSION:-unknown}' after sync, expected '$LOCAL_VERSION'." >&2
    exit 1
fi

RUN_ARGS=()
for f in "${FILTERS[@]}"; do
    RUN_ARGS+=(--filter "$f")
done
if [ -n "$TIMEOUT" ]; then
    RUN_ARGS+=(--timeout "$TIMEOUT")
fi

echo "== Running tests against $BASE (log: $LOG) ..."
set +e
ETHOS_TEST_BASE="$BASE" "$PY" run_tests.py "${RUN_ARGS[@]}" 2>&1 | tee "$LOG"
tests_rc=${PIPESTATUS[0]}
"$PY" scripts/triage_suite.py "$LOG" --markdown
triage_rc=$?
set -e
# Issue #341: leave the VM healthy for the next session — package installs can
# wedge the guest mid-run; detect and auto-restore now instead of making the
# next worker discover it. Never changes tests_rc/triage_rc semantics.
echo "== Post-run wedge check ..."
wedge_rc=0
run_wedge_guard check || wedge_rc=$?
if [ "$wedge_rc" = "3" ]; then
    echo "== Wedge detected after run — auto-restoring so the next session starts clean ..." >&2
    run_wedge_guard guard ||
        echo "WARNING: post-run wedge recovery failed — run ./scripts/qa-vm-ctl.sh status." >&2
fi

echo "== Log: $LOG"
if [ "$tests_rc" -ne 0 ]; then
    echo "Tests failed (rc=$tests_rc)." >&2
fi
if [ "$triage_rc" -ne 0 ]; then
    echo "Triage flagged failures (rc=$triage_rc)." >&2
fi
[ "$tests_rc" -eq 0 ] && [ "$triage_rc" -eq 0 ]
