#!/usr/bin/env bash
# QA VM wedge guard — detect the documented #332 wedge signature and auto-restore (#341).
#
# The QA VM guest can wedge during package installs (inbound SLIRP hostfwd stall —
# docs/vm-testing.md § "Inbound network-path failure"): VMM says the VM is running,
# the guest API answers 000/timeouts and SSH stalls at banner exchange while the
# guest itself stays healthy. Recovery is `qa-vm-ctl.sh restore` (~40 s); this helper
# detects the signature and triggers it automatically so a worker session does not
# burn time on stop/start cycles that never recovered an observed wedge.
#
# Usage:
#   scripts/qa-vm-wedge-guard.sh check [--log FILE] [--retries N]
#       Probe only. Exit 0 = no wedge, 3 = wedge signature detected, 1 = error.
#   scripts/qa-vm-wedge-guard.sh guard [--log FILE] [--retries N]
#       Detect, then on wedge trigger `qa-vm-ctl.sh restore` + health re-check and
#       log detection/recovery timestamps. Exit 0 = healthy or recovered, 1 = error.
#   scripts/qa-vm-wedge-guard.sh --dry-run [...]
#       Alias for `check` — never restores (same exit codes).
#
# Options:
#   --log FILE    append timestamped evidence lines to FILE
#                 (default: $QA_VM_WEDGE_LOG or /tmp/qa-vm-wedge-guard.log)
#   --retries N   probe rounds before giving up on confirmation
#                 (default: $QA_WEDGE_RETRIES or 3; a wedge needs 2 consecutive
#                 signature rounds, fewer when N < 2)
#
# Env: ETHOS_TEST_ENV_FILE, ETHOS_TEST_BASE, VMM_URL (http://127.0.0.1:8095),
#      QA_VM_ID (vm-0fe778), ETHOS_TEST_SSH_HOST/PORT, QA_WEDGE_RETRIES,
#      QA_WEDGE_POLL_INTERVAL (default 5; 0 disables inter-probe sleep),
#      QA_WEDGE_BANNER_TIMEOUT (default 15), QA_WEDGE_RESTORE_WAIT (default 180).
#
# Test injection (no real wedge needed — probes are answered from env, the host
# guard and the env file are skipped): QA_WEDGE_MOCK_VMM_STATE,
# QA_WEDGE_MOCK_API_CODE, QA_WEDGE_MOCK_SSH_BANNER (ok|stall|refused),
# QA_WEDGE_MOCK_CTL (path to a fake qa-vm-ctl.sh used instead of the real one).
# Secrets are never echoed or put in argv; restore delegates to qa-vm-ctl.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

usage() {
    awk 'NR==1{next} /^set -euo pipefail$/{exit} {sub(/^# ?/, ""); print}' "$0"
}

die() {
    echo "qa-vm-wedge-guard: $*" >&2
    exit 1
}

ENV_FILE="${ETHOS_TEST_ENV_FILE:-$HOME/.config/ethos/test-password.env}"
MOCKS_SET=0
for v in QA_WEDGE_MOCK_VMM_STATE QA_WEDGE_MOCK_API_CODE QA_WEDGE_MOCK_SSH_BANNER; do
    [ -n "${!v:-}" ] && MOCKS_SET=1
done
if [ "$MOCKS_SET" = "0" ] && [ -r "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

VMM_URL="${VMM_URL:-http://127.0.0.1:8095}"
VM_ID="${QA_VM_ID:-vm-0fe778}"
BASE="${ETHOS_TEST_BASE:-http://localhost:18190}"
SSH_HOST="${ETHOS_TEST_SSH_HOST:-localhost}"
SSH_PORT="${ETHOS_TEST_SSH_PORT:-18191}"
RETRIES="${QA_WEDGE_RETRIES:-3}"
POLL="${QA_WEDGE_POLL_INTERVAL:-5}"
BANNER_TIMEOUT="${QA_WEDGE_BANNER_TIMEOUT:-15}"
RESTORE_WAIT="${QA_WEDGE_RESTORE_WAIT:-180}"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3 || true)"
[ -n "${PY:-}" ] && [ -x "$PY" ] || die "python3 not found"

BASE="${BASE%/}"
CTL_SCRIPT="${QA_WEDGE_MOCK_CTL:-$ROOT/scripts/qa-vm-ctl.sh}"

guard_qa_vm_host() {
    # Same #226 guard as qa-vm-ctl.sh: the canonical QA VM (vm-0fe778) lives only
    # on qwen4 192.168.50.119 — never touch a localhost VMM elsewhere. Skipped
    # under QA_WEDGE_MOCK_* injection (nothing real is probed then).
    local targets="$VMM_URL $BASE $SSH_HOST" addrs
    case "$targets" in
    *192.168.50.119*) return 0 ;;
    esac
    addrs="$(ip -4 -o addr show 2>/dev/null || true)"
    case "$addrs" in
    *192.168.50.119/*) return 0 ;;
    esac
    case "$targets" in
    *localhost* | *127.0.0.1*)
        die "this host is not 192.168.50.119 and the QA VM targets are localhost/127.0.0.1 — the QA VM (vm-0fe778) exists only on qwen4 192.168.50.119; refusing to touch a local VMM"
        ;;
    esac
}

if [ "$MOCKS_SET" = "0" ]; then
    guard_qa_vm_host
fi

ACTION=""
LOG_FILE="${QA_VM_WEDGE_LOG:-/tmp/qa-vm-wedge-guard.log}"
while [ $# -gt 0 ]; do
    case "$1" in
    check | guard | --dry-run)
        if [ -n "$ACTION" ]; then
            die "one action required: check | guard | --dry-run"
        fi
        ACTION="$1"; shift
        ;;
    --log)
        [ $# -ge 2 ] || die "--log needs a value"
        LOG_FILE="$2"; shift 2
        ;;
    --retries)
        [ $# -ge 2 ] || die "--retries needs a value"
        RETRIES="$2"; shift 2
        ;;
    -h | --help | help)
        usage; exit 0
        ;;
    *)
        echo "qa-vm-wedge-guard: unknown option: $1 (try --help)" >&2; exit 2
        ;;
    esac
done
[ "$ACTION" = "--dry-run" ] && ACTION="check"
[ -n "$ACTION" ] || {
    usage >&2; exit 2
}

log_line() {
    local line="qa-vm-wedge-guard $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"
    echo "$line"
    if [ -n "$LOG_FILE" ]; then
        echo "$line" >>"$LOG_FILE" 2>/dev/null || true
    fi
}

probe_vmm_state() {
    if [ -n "${QA_WEDGE_MOCK_VMM_STATE:-}" ]; then
        printf '%s' "$QA_WEDGE_MOCK_VMM_STATE"
        return 0
    fi
    curl -fsS --max-time 5 "$VMM_URL/api/vms/$VM_ID" 2>/dev/null |
        "$PY" -c 'import json,sys; d=json.load(sys.stdin); print((d.get("item") or d).get("status","unknown"))' ||
        echo unreachable
}

probe_api_code() {
    if [ -n "${QA_WEDGE_MOCK_API_CODE:-}" ]; then
        printf '%s' "$QA_WEDGE_MOCK_API_CODE"
        return 0
    fi
    curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$BASE/api/system/status" || true
}

probe_ssh_banner() {
    # ok | stall | refused — the #332 wedge stalls at banner exchange (TCP open,
    # no SSH banner), which is what separates it from a plain boot or a stopped VM.
    if [ -n "${QA_WEDGE_MOCK_SSH_BANNER:-}" ]; then
        printf '%s' "$QA_WEDGE_MOCK_SSH_BANNER"
        return 0
    fi
    if ! timeout 5 bash -c "exec 3<>/dev/tcp/$SSH_HOST/$SSH_PORT" 2>/dev/null; then
        echo refused
        return 0
    fi
    if timeout "$BANNER_TIMEOUT" bash -c \
        "exec 3<>/dev/tcp/$SSH_HOST/$SSH_PORT; IFS= read -r _banner <&3" 2>/dev/null; then
        echo ok
    else
        echo stall
    fi
}

LAST_ROUND=""
wedge_round() {
    local state code banner
    state="$(probe_vmm_state)"
    code="$(probe_api_code)"
    banner="$(probe_ssh_banner)"
    LAST_ROUND="vmm=$state api=${code:-000} ssh=$banner"
    # Documented signature: qemu running + guest API dead + SSH banner stall.
    if [ "$state" = "running" ] && { [ "${code:-000}" != "401" ] && [ "${code:-000}" != "200" ]; } &&
        [ "$banner" = "stall" ]; then
        return 0
    fi
    return 1
}

detect_wedge() {
    local rounds="$RETRIES" needed=2 i votes=0
    case "$rounds" in (*[!0-9]* | "") die "--retries needs a number: $rounds" ;; esac
    [ "$rounds" -lt 2 ] && needed="$rounds"
    for ((i = 1; i <= rounds; i++)); do
        if wedge_round; then
            votes=$((votes + 1))
            log_line "PROBE wedge-signature round $i/$rounds ($LAST_ROUND)"
            if [ "$votes" -ge "$needed" ]; then
                return 0
            fi
        else
            log_line "PROBE no-wedge round $i/$rounds ($LAST_ROUND)"
            votes=0
        fi
        if [ "$i" -lt "$rounds" ] && [ "$POLL" -gt 0 ]; then
            sleep "$POLL"
        fi
    done
    return 1
}

recover() {
    log_line "WEDGE DETECTED ($LAST_ROUND) — triggering auto-restore (issue #341)"
    local rc=0 hrc=0
    "$CTL_SCRIPT" restore || rc=$?
    "$CTL_SCRIPT" health --wait "$RESTORE_WAIT" || hrc=$?
    log_line "RECOVERY restore_rc=$rc health_rc=$hrc"
    if [ "$rc" -eq 0 ] && [ "$hrc" -eq 0 ]; then
        return 0
    fi
    return 1
}

if [ "$ACTION" = "check" ]; then
    if detect_wedge; then
        log_line "VERDICT wedge ($LAST_ROUND)"
        exit 3
    fi
    log_line "VERDICT healthy ($LAST_ROUND)"
    exit 0
fi

# guard: detect once, restore on wedge.
if detect_wedge; then
    recover || {
        log_line "RECOVERY FAILED — run ./scripts/qa-vm-ctl.sh status"
        exit 1
    }
    exit 0
fi
log_line "VERDICT healthy ($LAST_ROUND) — nothing to do"
exit 0
