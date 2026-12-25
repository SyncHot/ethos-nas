#!/usr/bin/env bash
# Keep the QA VM (vm-0fe778 on qwen4 192.168.50.119) on the latest signed core
# release. Runs from the ethos-qa-vm-release-sync.timer user unit; also safe to
# run manually after a release (#504).
#
# The release is taken from `origin/master:releases/index.json`, verified with
# the pinned Ed25519 key, and synced into /opt/ethos-nas as a git archive. The
# marker /opt/ethos-nas/.ethos-release (<version> <git_sha_full>) makes an
# already-synced VM a no-op; a per-ticket --wip sync removes the marker, so the
# next timer tick restores the released tree.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ENV_FILE="${ETHOS_TEST_ENV_FILE:-$HOME/.config/ethos/test-password.env}"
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
            echo "qa-vm-sync-release: this host is not 192.168.50.119 and the QA VM targets are localhost/127.0.0.1 — the QA VM (vm-0fe778) exists only on qwen4 192.168.50.119; refusing to touch a local VMM." >&2
            exit 1
            ;;
        esac
        ;;
    esac
    ;;
esac

PY="${PYTHON:-$ROOT/.venv/bin/python}"
for cmd in curl git scp ssh tar; do
    command -v "$cmd" >/dev/null 2>&1 || {
        echo "Missing required command: $cmd" >&2; exit 1
    }
done
[ -x "$PY" ] || {
    echo "Python interpreter not executable: $PY" >&2; exit 1
}

SSH_KEY="${ETHOS_TEST_SSH_KEY:-$HOME/.ssh/ethos-qa}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
POLL_SECONDS="${QA_VM_POLL_INTERVAL:-5}"
API_WAIT="${QA_VM_API_WAIT:-180}"

# Serialize with qa-vm-run.sh / qa-vm-ctl.sh so a release sync cannot corrupt a
# running suite or a restarted guest. If another run holds the lock, skip this
# tick and let the timer retry (QA_VM_WAIT defaults to 30s).
LOCK_FILE="${QA_VM_LOCK_FILE:-/tmp/ethos-qa-vm.lock}"
if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE" || {
        echo "Cannot open QA VM lock: $LOCK_FILE" >&2; exit 1
    }
    if ! flock -w "${QA_VM_RELEASE_LOCK_WAIT:-30}" 9; then
        echo "== QA VM lock busy ($LOCK_FILE); skipping release sync until the next tick."
        exit 0
    fi
else
    echo "WARNING: flock not found; QA VM release sync is not serialized." >&2
fi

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

if ! is_healthy; then
    echo "== QA VM API is not healthy at $BASE (HTTP $(health_code)); leaving release sync for the next tick."
    exit 0
fi

USE_SSH_KEY=0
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

echo "== Refreshing origin/master and resolving the latest signed release ..."
if ! git fetch --quiet origin master --tags; then
    echo "ERROR: git fetch origin failed" >&2
    exit 1
fi

LATEST_JSON="$("$PY" - <<'PY'
import base64
import json
import re
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

def git(*args):
    return subprocess.check_output(["git", *args])

config_text = Path("backend/config.py").read_text(encoding="utf-8")
match = re.search(r'^RELEASE_PUBKEY_B64\s*=\s*"([^"]+)"', config_text, re.MULTILINE)
if not match:
    raise SystemExit("ERROR: RELEASE_PUBKEY_B64 not found in backend/config.py")

payload = git("show", "origin/master:releases/index.json")
sig = git("show", "origin/master:releases/index.json.sig").decode("ascii", "replace").strip()
try:
    Ed25519PublicKey.from_public_bytes(base64.b64decode(match.group(1))).verify(
        base64.b64decode(sig), payload
    )
except Exception as exc:
    raise SystemExit(f"ERROR: signed release index failed verification: {exc}")

data = json.loads(payload)
latest = data.get("latest") or (data.get("releases") or [None])[0]
if not isinstance(latest, dict) or not latest.get("version") or not latest.get("git_sha_full"):
    raise SystemExit("ERROR: release index has no latest entry")
print(latest["version"], latest["git_sha_full"], int(latest.get("build") or 0))
PY
)"
IFS=' ' read -r LATEST_VERSION LATEST_SHA LATEST_BUILD <<< "$LATEST_JSON"
case "$LATEST_VERSION" in
*[!0-9A-Za-z._-]* | "") echo "Invalid release version: $LATEST_VERSION" >&2; exit 1 ;;
esac
case "$LATEST_SHA" in
*[!0-9a-f]* | "") echo "Invalid release sha: $LATEST_SHA" >&2; exit 1 ;;
esac

if ! git cat-file -e "$LATEST_SHA^{commit}" 2>/dev/null; then
    echo "== Release commit $LATEST_SHA not fetched yet; fetching tag v$LATEST_VERSION ..."
    git fetch --quiet origin "refs/tags/v$LATEST_VERSION:refs/tags/v$LATEST_VERSION" || true
    if ! git cat-file -e "$LATEST_SHA^{commit}" 2>/dev/null; then
        echo "ERROR: release commit $LATEST_SHA is not available locally after fetch." >&2
        exit 1
    fi
fi

MARKER="${LATEST_VERSION} ${LATEST_SHA}"
REMOTE_MARKER="$(ssh_qa 'cat /opt/ethos-nas/.ethos-release 2>/dev/null || true' 2>/dev/null | tr -d '\r' | head -1 || true)"
if [ "$REMOTE_MARKER" = "$MARKER" ]; then
    echo "== QA VM already on latest release v${LATEST_VERSION} (${LATEST_SHA:0:7})."
    exit 0
fi

echo "== Syncing QA VM to latest release v${LATEST_VERSION} (${LATEST_SHA:0:7}, build ${LATEST_BUILD}) ..."
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
TGZ="ethos-release-sync-$$.tar.gz"

REQ_HASH="$(git show "$LATEST_SHA:requirements.txt" | sha256sum | awk '{print $1}')"
git archive --format=tar.gz -o "$TMP_DIR/$TGZ" "$LATEST_SHA"
echo "== Uploading to $ETHOS_TEST_USER@$SSH_HOST:$SSH_PORT ..."
scp_qa "$TMP_DIR/$TGZ" "$ETHOS_TEST_USER@$SSH_HOST:/tmp/$TGZ"

{
    printf '%s\n' "$ETHOS_TEST_PASSWORD"
    cat <<EOF
set -euo pipefail
cd /opt/ethos-nas
find . -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} +
tar -xzf /tmp/$TGZ -C /opt/ethos-nas
rm -f /tmp/$TGZ
printf '%s\n' '$MARKER' > /opt/ethos-nas/.ethos-release
chown -R ethos-nas:ethos-nas /opt/ethos-nas
REQ_STAMP=/opt/ethos-nas/.venv/.ethos-requirements.sha256
if [ "\$(cat "\$REQ_STAMP" 2>/dev/null || true)" != "$REQ_HASH" ]; then
  runuser -u ethos-nas -- /opt/ethos-nas/.venv/bin/pip install -q -r requirements.txt
  printf '%s\n' "$REQ_HASH" > "\$REQ_STAMP"
  chown ethos-nas:ethos-nas "\$REQ_STAMP"
else
  echo "== requirements.txt unchanged; skipping pip install"
fi
mkdir -p /etc/systemd/system/ethos-nas.service.d
printf '[Service]\\nUMask=000\\n' > /etc/systemd/system/ethos-nas.service.d/override.conf
systemctl daemon-reload
systemctl restart ethos-nas
EOF
} | ssh_qa 'sudo -S -p "" bash -s'

echo "== Waiting up to ${API_WAIT}s for the VM API (poll every ${POLL_SECONDS}s) ..."
if ! wait_healthy; then
    echo "VM API did not come back at $BASE after ${API_WAIT}s (check ./scripts/qa-vm-ctl.sh status)." >&2
    exit 1
fi

REMOTE_VERSION=""
elapsed=0
while :; do
    REMOTE_VERSION="$(remote_version 2>/dev/null || true)"
    [ "$REMOTE_VERSION" = "$LATEST_VERSION" ] && break
    remaining=$((API_WAIT - elapsed))
    [ "$remaining" -le 0 ] && break
    delay=$([ "$remaining" -gt "$POLL_SECONDS" ] && echo "$POLL_SECONDS" || echo "$remaining")
    echo "   ... VM version not ready yet (got ${REMOTE_VERSION:-unknown}, expected $LATEST_VERSION); checking again in ${delay}s ..."
    sleep "$delay"
    elapsed=$((elapsed + delay))
done

if [ "$REMOTE_VERSION" != "$LATEST_VERSION" ]; then
    echo "ERROR: VM reports '${REMOTE_VERSION:-unknown}' after release sync, expected '$LATEST_VERSION'." >&2
    exit 1
fi

echo "== QA VM is now on latest release v${LATEST_VERSION} (${LATEST_SHA:0:7})."
