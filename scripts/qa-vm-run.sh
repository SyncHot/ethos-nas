#!/usr/bin/env bash
# QA VM runner — sync the candidate tree to the ethos-qa VM, verify the running
# APP_VERSION, run tests against ETHOS_TEST_BASE, then triage the log.
#
# Usage:
#   scripts/qa-vm-run.sh                      # sync HEAD, full suite
#   scripts/qa-vm-run.sh --filter auth        # sync HEAD, filtered subset
#   scripts/qa-vm-run.sh --wip --filter logs  # sync the working tree (WIP)
#   scripts/qa-vm-run.sh --no-sync            # test the current VM build
#
# Options:
#   --filter SUBSTR   pass through to run_tests.py (repeatable)
#   --timeout SEC     per-test timeout for run_tests.py (default: 900)
#   --wip             sync the uncommitted working tree instead of HEAD
#   --no-sync         skip sync; test whatever is currently installed on the VM
#   -h, --help        show this help
#
# Credentials come from ~/.config/ethos/test-password.env (override with
# ETHOS_TEST_ENV_FILE): ETHOS_TEST_BASE, ETHOS_TEST_USER, ETHOS_TEST_PASSWORD.
# SSH defaults to the ETHOS_TEST_BASE host on port 18191 (override with
# ETHOS_TEST_SSH_HOST / ETHOS_TEST_SSH_PORT). Secrets are never echoed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

usage() {
    sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
}

ENV_FILE="${ETHOS_TEST_ENV_FILE:-$HOME/.config/ethos/test-password.env}"
SYNC_MODE="head" # head | wip | none
FILTERS=()
TIMEOUT=""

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
PY="${PYTHON:-$ROOT/.venv/bin/python}"

for cmd in curl sshpass scp tar; do
    command -v "$cmd" >/dev/null 2>&1 || {
        echo "Missing required command: $cmd" >&2; exit 1
    }
done
[ -x "$PY" ] || {
    echo "Python interpreter not executable: $PY" >&2; exit 1
}

health_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$BASE/api/system/status" || true
}

is_healthy() {
    local code
    code="$(health_code)"
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

if ! is_healthy; then
    echo "QA VM is not answering at $BASE (HTTP $(health_code). Start it via VMM http://127.0.0.1:8095)." >&2
    exit 1
fi

export SSHPASS="$ETHOS_TEST_PASSWORD"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
ssh_qa() {
    sshpass -e ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" "$ETHOS_TEST_USER@$SSH_HOST" "$@"
}
scp_qa() {
    sshpass -e scp "${SSH_OPTS[@]}" -P "$SSH_PORT" "$@"
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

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

    echo "== Installing on VM and restarting ethos-nas ..."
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
runuser -u ethos-nas -- /opt/ethos-nas/.venv/bin/pip install -q -r requirements.txt
systemctl restart ethos-nas
EOF
    } | ssh_qa 'sudo -S -p "" bash -s'

    echo "== Waiting for the VM API ..."
    for _ in $(seq 1 60); do
        is_healthy && break
        sleep 1
    done
    if ! is_healthy; then
        echo "VM API did not come back at $BASE after restart." >&2
        exit 1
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
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)

token = request("/api/auth/login", {
    "username": os.environ["ETHOS_TEST_USER"],
    "password": os.environ["ETHOS_TEST_PASSWORD"],
})["token"]
print(request("/api/system/version", token=token).get("version", ""))
PY
}

REMOTE_VERSION=""
for _ in $(seq 1 10); do
    REMOTE_VERSION="$(remote_version 2>/dev/null || true)"
    [ "$REMOTE_VERSION" = "$LOCAL_VERSION" ] && break
    sleep 1
done

echo "== APP_VERSION: local=$LOCAL_VERSION vm=${REMOTE_VERSION:-unknown}"
if [ "$SYNC_MODE" = "none" ]; then
    if [ "$REMOTE_VERSION" != "$LOCAL_VERSION" ]; then
        echo "WARNING: VM build differs from local APP_VERSION (--no-sync)." >&2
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

LOG="${QA_VM_LOG:-/tmp/qa-vm-suite-$(date +%Y%m%d-%H%M%S).log}"
echo "== Running tests against $BASE (log: $LOG) ..."
set +e
ETHOS_TEST_BASE="$BASE" "$PY" run_tests.py "${RUN_ARGS[@]}" 2>&1 | tee "$LOG"
tests_rc=${PIPESTATUS[0]}
"$PY" scripts/triage_suite.py "$LOG" --markdown
triage_rc=$?
set -e

echo "== Log: $LOG"
if [ "$tests_rc" -ne 0 ]; then
    echo "Tests failed (rc=$tests_rc)." >&2
fi
if [ "$triage_rc" -ne 0 ]; then
    echo "Triage flagged failures (rc=$triage_rc)." >&2
fi
[ "$tests_rc" -eq 0 ] && [ "$triage_rc" -eq 0 ]
