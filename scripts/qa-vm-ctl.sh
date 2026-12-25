#!/usr/bin/env bash
# QA VM lifecycle helper — safe status/health/start/stop/restore/setup/ssh/preflight for ethos-qa.
#
# Usage:
#   scripts/qa-vm-ctl.sh status              # VMM state, :18190 health, SSH port, zombies
#   scripts/qa-vm-ctl.sh health [--wait SEC] # HTTP 401/200 health probe (bounded wait)
#   scripts/qa-vm-ctl.sh start|stop|restart
#   scripts/qa-vm-ctl.sh restore [snapshot]  # stop, copy clean snapshot, start, best-effort setup
#   scripts/qa-vm-ctl.sh setup               # install SSH key + UMask=000 drop-in, restart
#   scripts/qa-vm-ctl.sh install-key         # create/install ~/.ssh/ethos-qa on the guest
#   scripts/qa-vm-ctl.sh ssh [command...]    # SSH as qa (key preferred, password fallback)
#   scripts/qa-vm-ctl.sh preflight           # VM health + host memory pressure check (#329)
#
# Env: ETHOS_TEST_ENV_FILE, ETHOS_TEST_BASE, ETHOS_TEST_USER, ETHOS_TEST_PASSWORD,
#      QA_VM_ID (vm-0fe778), VMM_URL (http://127.0.0.1:8095),
#      QA_VM_SNAPSHOT_DIR (/home/ethos-vm/$QA_VM_ID),
#      QA_VM_DISK ($QA_VM_SNAPSHOT_DIR/disk0.qcow2),
#      QA_VM_SNAPSHOT (disk0.clean-v2.56.14.qcow2),
#      ETHOS_TEST_SSH_KEY (~/.ssh/ethos-qa), ETHOS_TEST_SSH_HOST, ETHOS_TEST_SSH_PORT.
# Secrets are never echoed or put in argv; password fallback uses sshpass -e.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

usage() {
    awk 'NR==1{next} /^set -euo pipefail$/{exit} {sub(/^# ?/, ""); print}' "$0"
}

ENV_FILE="${ETHOS_TEST_ENV_FILE:-$HOME/.config/ethos/test-password.env}"
if [ -r "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

# Resolve every default AFTER sourcing the env file, so QA_VM_ID,
# QA_VM_SNAPSHOT_DIR, QA_VM_DISK and ETHOS_TEST_* from the credentials file win
# over the built-in fallbacks (issue #226: they used to be resolved first and
# silently ignored the env file).
VMM_URL="${VMM_URL:-http://127.0.0.1:8095}"
VM_ID="${QA_VM_ID:-vm-0fe778}"
BASE="${ETHOS_TEST_BASE:-http://localhost:18190}"
SSH_HOST="${ETHOS_TEST_SSH_HOST:-localhost}"
SSH_PORT="${ETHOS_TEST_SSH_PORT:-18191}"
SSH_USER="${ETHOS_TEST_USER:-qa}"
SSH_KEY="${ETHOS_TEST_SSH_KEY:-$HOME/.ssh/ethos-qa}"
SNAP_DIR="${QA_VM_SNAPSHOT_DIR:-/home/ethos-vm/$VM_ID}"
DISK="${QA_VM_DISK:-$SNAP_DIR/disk0.qcow2}"
DEFAULT_SNAPSHOT="${QA_VM_SNAPSHOT:-disk0.clean-v2.56.14.qcow2}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
POLL_SECONDS="${QA_VM_POLL_INTERVAL:-5}"
LOCK_FILE="${QA_VM_LOCK_FILE:-/tmp/ethos-qa-vm.lock}"
BASE="${BASE%/}"

die() {
    echo "qa-vm-ctl: $*" >&2
    exit 1
}

need() {
    command -v "$1" >/dev/null 2>&1 || die "missing required command: $1"
}

guard_qa_vm_host() {
    # The canonical QA VM (vm-0fe778) lives only on qwen4 192.168.50.119. On any
    # other host, localhost/127.0.0.1 points at a different VMM (e.g. the local
    # ethos-vmm container on the NAS 192.168.50.215) — refuse instead of touching it.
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

acquire_vm_lock() {
    command -v flock >/dev/null 2>&1 || {
        echo "qa-vm-ctl: WARNING: flock not found; lifecycle action is not serialized" >&2
        return 0
    }
    exec 9>"$LOCK_FILE" || die "cannot open QA VM lock: $LOCK_FILE"
    if ! flock -n 9; then
        echo "qa-vm-ctl: another QA VM run holds $LOCK_FILE; waiting ..." >&2
        flock 9 || die "could not acquire QA VM lock: $LOCK_FILE"
    fi
}

vmm_get() {
    curl -fsS --max-time 5 "$VMM_URL/api/vms/$VM_ID"
}

vmm_state() {
    vmm_get | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print((d.get("item") or d).get("status","unknown"))'
}

vmm_info() {
    vmm_get | "$PY" -c 'import json,sys; d=(json.load(sys.stdin).get("item") or {}); print "%s %s vcpu=%s mem=%sMB" % (d.get("status","?"), d.get("name",d.get("id","?")), d.get("vcpu","?"), d.get("memory_mb","?"))'
}

vmm_action() {
    local action="$1"
    curl -fsS --max-time 20 -X POST "$VMM_URL/api/vms/$VM_ID/action" \
        -H 'Content-Type: application/json' -d "{\"action\":\"$action\"}" >/dev/null
}

health_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$BASE/api/system/status" || true
}

is_healthy() {
    local code
    code="$(health_code)"
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

key_works() {
    [ -f "$SSH_KEY" ] || return 1
    ssh -n "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5 \
        -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" true >/dev/null 2>&1
}

ssh_qa_exec() {
    if [ -f "$SSH_KEY" ] && key_works; then
        ssh "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
            -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" "$@"
    else
        [ -n "${ETHOS_TEST_PASSWORD:-}" ] || die "no usable SSH key ($SSH_KEY) and ETHOS_TEST_PASSWORD missing"
        need sshpass
        SSHPASS="$ETHOS_TEST_PASSWORD" sshpass -e ssh "${SSH_OPTS[@]}" \
            -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" "$@"
    fi
}

run_root_script() {
    local script="$1"
    [ -n "${ETHOS_TEST_PASSWORD:-}" ] || die "root script needs ETHOS_TEST_PASSWORD (env file)"
    {
        printf '%s\n' "$ETHOS_TEST_PASSWORD"
        printf '%s\n' "$script"
    } | ssh_qa_exec 'sudo -S -p "" bash -s'
}

wait_state() {
    local want="$1" timeout="${2:-30}" i state
    for ((i = 0; i < timeout; i++)); do
        state="$(vmm_state 2>/dev/null || echo unknown)"
        if [ "$state" = "$want" ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

wait_ready() {
    local timeout="${1:-150}" i state code remaining
    for ((i = 0; i < timeout; i += POLL_SECONDS)); do
        state="$(vmm_state 2>/dev/null || echo unknown)"
        code="$(health_code)"
        if [ "$state" = "running" ] && { [ "$code" = "401" ] || [ "$code" = "200" ]; }; then
            echo "qa-vm-ctl: VM ready (state=$state, HTTP $code, ${i}s)"
            return 0
        fi
        remaining=$((timeout - i))
        [ "$remaining" -gt "$POLL_SECONDS" ] && remaining="$POLL_SECONDS"
        [ "$remaining" -gt 0 ] && sleep "$remaining"
    done
    echo "qa-vm-ctl: VM not ready after ${timeout}s (state=${state:-unknown}, HTTP ${code:-000})" >&2
    return 1
}

zombie_qemu_count() {
    ps -eo stat=,comm= 2>/dev/null | awk '$1 ~ /^Z/ && $2 ~ /^qemu/ {n++} END {print n+0}'
}

cmd_status() {
    need curl
    local state code zombies
    state="$(vmm_state 2>&1 || echo unreachable)"
    code="$(health_code)"
    zombies="$(zombie_qemu_count)"
    echo "VMM: $VMM_URL  VM: $VM_ID"
    if [ "$state" = "unreachable" ]; then
        echo "state: unreachable"
    else
        vmm_info 2>/dev/null || echo "state: $state"
    fi
    echo "health: HTTP ${code:-000} ($BASE)"
    if timeout 3 bash -c "exec 3<>/dev/tcp/$SSH_HOST/$SSH_PORT" 2>/dev/null; then
        echo "ssh: $SSH_HOST:$SSH_PORT open"
    else
        echo "ssh: $SSH_HOST:$SSH_PORT closed/timeout"
    fi
    echo "zombie qemu (defunct): $zombies"
    if [ "$state" = "running" ]; then
        if ! is_healthy; then
            echo "WARNING: VMM says running but API is not healthy — VM may be wedged; try stop/start or restore." >&2
        fi
    fi
    if [ "$zombies" -gt 0 ]; then
        echo "WARNING: $zombies defunct qemu children — VMM container leak; restart ethos-vmm only when the VM is stopped." >&2
    fi
}

cmd_health() {
    need curl
    local wait=0
    if [ "${1:-}" = "--wait" ]; then
        wait="${2:?--wait needs seconds}"
    elif [ -n "${1:-}" ]; then
        die "usage: qa-vm-ctl.sh health [--wait SEC]"
    fi
    local start=$SECONDS code
    while true; do
        code="$(health_code)"
        if [ "$code" = "401" ] || [ "$code" = "200" ]; then
            echo "health: OK (HTTP $code, $((SECONDS - start))s)"
            return 0
        fi
        if [ $((SECONDS - start)) -ge "$wait" ]; then
            break
        fi
        local remain=$((wait - (SECONDS - start)))
        [ "$remain" -gt "$POLL_SECONDS" ] && remain="$POLL_SECONDS"
        [ "$remain" -gt 0 ] && sleep "$remain"
    done
    echo "health: DOWN (HTTP ${code:-000}, waited $((SECONDS - start))s)" >&2
    return 1
}

cmd_preflight() {
    # Host-pressure + VM health preflight before heavy QA work (multi-GB docker
    # pulls, package installs). Issue #329: host memory pressure (strata-host /
    # llama-server / sd-server on qwen4) stalls the qemu guest during heavy I/O —
    # SSH/PAM logins hang while resident processes keep answering. Issue #332:
    # wedges ALSO recurred with this preflight passing — the real mechanism was
    # a qemu SLIRP inbound-delivery stall during install-time docker churn
    # (guest healthy, host forwards never delivered; resolved 2026-12-22 by the
    # tap/bridge guest networking, ethos-packages#73). The wedge risk below only
    # applies when ethos-vmm runs in SLIRP fallback mode (VMM_NET_MODE != tap).
    # See docs/vm-testing.md "Inbound network-path failure" and "Resolution —
    # tap/bridge guest networking".
    need curl
    local rc=0 state code
    state="$(vmm_state 2>&1 || echo unreachable)"
    code="$(health_code)"
    echo "vm: state=$state health=HTTP ${code:-000} ($BASE)"
    if [ "$state" != "running" ] || { [ "$code" != "401" ] && [ "$code" != "200" ]; }; then
        echo "PREFLIGHT FAIL: VM not healthy — recover with stop/start or restore first." >&2
        rc=1
    fi
    if timeout 8 bash -c "exec 3<>/dev/tcp/$SSH_HOST/$SSH_PORT" 2>/dev/null; then
        echo "vm: ssh port open"
    else
        echo "PREFLIGHT FAIL: SSH port $SSH_HOST:$SSH_PORT closed/timeout." >&2
        rc=1
    fi
    local memtot memavail swaptot swapfree mem_pct swap_pct psi
    memtot=$(awk '/^MemTotal/{print $2}' /proc/meminfo)
    memavail=$(awk '/^MemAvailable/{print $2}' /proc/meminfo)
    swaptot=$(awk '/^SwapTotal/{print $2}' /proc/meminfo)
    swapfree=$(awk '/^SwapFree/{print $2}' /proc/meminfo)
    psi=$(awk '/^some/{print $2}' /proc/pressure/memory 2>/dev/null | cut -d= -f2)
    [ -n "$psi" ] || psi=0
    mem_pct=$(awk -v a="$memavail" -v t="$memtot" 'BEGIN{printf "%.0f", (t>0)?a*100/t:0}')
    swap_pct=$(awk -v u="$swaptot" -v f="$swapfree" 'BEGIN{printf "%.0f", (u>0)?(u-f)*100/u:0}')
    echo "host: memavail=${mem_pct}% swap_used=${swap_pct}% psi_mem_full_avg10=$psi"
    # HARD = the #329 stall signature: PSI memory full > 5 (incident showed ~12)
    # or almost no memory left. Elevated-but-calm states (high swap, low
    # MemAvailable, PSI ~0) only warn — the guest stayed responsive there.
    local hard=0
    [ "$mem_pct" -lt 10 ] && hard=1
    awk -v p="$psi" 'BEGIN{exit !(p>5)}' && hard=1
    if [ "$hard" = "1" ]; then
        echo "PREFLIGHT FAIL: host under HARD memory pressure — the QA VM guest can wedge" >&2
        echo "during heavy docker I/O (#329). Wait for pressure to clear or free" >&2
        echo "strata-host/llama-server/sd-server, then retry. See docs/vm-testing.md." >&2
        return 1
    fi
    if [ "$mem_pct" -lt 30 ] || [ "$swap_pct" -gt 30 ] || awk -v p="$psi" 'BEGIN{exit !(p>1)}'; then
        echo "PREFLIGHT WARNING: host memory pressure elevated — heavy pulls may be slow." >&2
    fi
    if [ "$rc" != "0" ]; then
        return "$rc"
    fi
    # #332: with the tap/bridge path up (VMM_NET_MODE=tap) heavy installs no
    # longer wedge the guest (verified 2026-12-23, mail-server install, zero
    # inbound probe failures). The SLIRP fallback still has the inbound stall,
    # so check the VMM net mode before heavy installs.
    echo "PREFLIGHT OK: VM healthy, host calm — proceed." >&2
    echo "NOTE (#332): heavy installs are safe on the tap/bridge path; the old" >&2
    echo "SLIRP inbound stall is gone. If ethos-vmm ever falls back to SLIRP" >&2
    echo "(VMM_NET_MODE != tap), install-time docker churn can wedge the guest —" >&2
    echo "re-apply the tap overlay (docs/vm-testing.md, ethos-packages#73)." >&2
}

cmd_start() {
    need curl
    local state
    state="$(vmm_state 2>&1 || echo unreachable)"
    if [ "$state" = "running" ] && is_healthy; then
        echo "qa-vm-ctl: already running and healthy"
        return 0
    fi
    if [ "$state" != "running" ]; then
        echo "qa-vm-ctl: starting $VM_ID ..."
        vmm_action start
        wait_state running 30 || die "VM did not enter running state"
    fi
    wait_ready 150 || die "VM API did not become healthy (try restore)"
}

cmd_stop() {
    need curl
    local state
    state="$(vmm_state 2>&1 || echo unreachable)"
    if [ "$state" = "stopped" ]; then
        echo "qa-vm-ctl: already stopped"
        return 0
    fi
    echo "qa-vm-ctl: stopping $VM_ID ..."
    vmm_action stop
    wait_state stopped 30 || die "VM did not stop within 30s"
    echo "qa-vm-ctl: stopped"
}

cmd_install_key() {
    need ssh-keygen
    if key_works; then
        echo "qa-vm-ctl: SSH key already installed ($SSH_KEY)"
        return 0
    fi
    [ -n "${ETHOS_TEST_PASSWORD:-}" ] || die "ETHOS_TEST_PASSWORD missing in $ENV_FILE"
    need sshpass
    if [ ! -f "$SSH_KEY" ]; then
        mkdir -p "$(dirname "$SSH_KEY")"
        ssh-keygen -q -t ed25519 -N '' -f "$SSH_KEY" -C "ethos-qa"
        chmod 600 "$SSH_KEY"
        echo "qa-vm-ctl: generated $SSH_KEY"
    fi
    local pub
    pub="$(cat "$SSH_KEY.pub")"
    SSHPASS="$ETHOS_TEST_PASSWORD" sshpass -e ssh "${SSH_OPTS[@]}" \
        -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" bash -s <<EOF
set -euo pipefail
mkdir -p ~/.ssh
chmod 700 ~/.ssh
touch ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
if ! grep -qxF '$pub' ~/.ssh/authorized_keys; then
    printf '%s\n' '$pub' >> ~/.ssh/authorized_keys
fi
EOF
    key_works || die "key installed but still does not authenticate"
    echo "qa-vm-ctl: SSH key installed ($SSH_KEY)"
}

cmd_setup() {
    cmd_install_key
    # ethos-packages#214: node powers the behavioral/XSS tests in the
    # ethos-packages suite (e.g. tests/test_video_metadata_escape.py) — without
    # it they are silent skips in the level-1 gate. Install it here so a fresh
    # VM/restore gets a gate that actually runs them. Best-effort: a failure
    # warns but does not abort setup; the packages gate prints its own NOTICE
    # when node is missing at run time.
    echo "qa-vm-ctl: ensuring node is installed (ethos-packages behavioral tests) ..."
    if ! run_root_script 'set -uo pipefail
if command -v node >/dev/null 2>&1; then
    exit 0
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq nodejs >/dev/null
command -v node >/dev/null 2>&1'; then
        echo "qa-vm-ctl: WARNING: node install failed — ethos-packages node-dependent tests will skip" >&2
    else
        echo "qa-vm-ctl: node ready ($(ssh_qa_exec 'node --version' 2>/dev/null || echo unknown))"
    fi
    echo "qa-vm-ctl: applying UMask=000 drop-in and restarting ethos-nas ..."
    if ! run_root_script 'set -euo pipefail
mkdir -p /etc/systemd/system/ethos-nas.service.d
printf "[Service]\nUMask=000\n" > /etc/systemd/system/ethos-nas.service.d/override.conf
systemctl daemon-reload
systemctl restart ethos-nas
'; then
        echo "qa-vm-ctl: UMask drop-in failed" >&2
        return 1
    fi
    if ! wait_ready 60; then
        echo "qa-vm-ctl: VM API unhealthy after setup restart" >&2
        return 1
    fi
    echo "qa-vm-ctl: setup complete (key + UMask=000 + node)"
}

cmd_restore() {
    need curl
    need sudo
    need sha256sum
    local snap="$DEFAULT_SNAPSHOT" no_setup=0
    while [ $# -gt 0 ]; do
        case "$1" in
        --no-setup)
            no_setup=1; shift
            ;;
        -*) die "unknown restore option: $1" ;;
        *)
            snap="$1"; shift
            ;;
        esac
    done
    if [ ! -f "$snap" ]; then
        if [ -f "$SNAP_DIR/$snap" ]; then
            snap="$SNAP_DIR/$snap"
        else
            die "snapshot not found: $snap (in $SNAP_DIR?)"
        fi
    fi
    [ -f "$DISK" ] || die "disk not found: $DISK"
    if [ -f "$snap.sha256" ]; then
        local want got
        want="$(awk '{print $1}' "$snap.sha256")"
        got="$(sha256sum "$snap" | awk '{print $1}')"
        [ "$want" = "$got" ] || die "snapshot checksum mismatch: $snap"
    else
        echo "qa-vm-ctl: WARNING no $snap.sha256; skipping checksum check" >&2
    fi
    local state
    state="$(vmm_state 2>&1 || echo unreachable)"
    if [ "$state" = "running" ]; then
        echo "qa-vm-ctl: stopping VM before restore ..."
        vmm_action stop
        wait_state stopped 30 || die "VM did not stop"
    fi
    echo "qa-vm-ctl: copying $(basename "$snap") -> $(basename "$DISK") ..."
    sudo -n cp "$snap" "$DISK" || die "sudo -n cp failed (restore cp rule missing?)"
    echo "qa-vm-ctl: starting VM ..."
    vmm_action start
    wait_state running 30 || die "VM did not start"
    wait_ready 180 || die "VM API not healthy after restore"
    if [ "$no_setup" = "1" ]; then
        echo "qa-vm-ctl: --no-setup — remember to re-apply UMask=000 and packages"
    else
        cmd_setup || {
            echo "qa-vm-ctl: WARNING setup failed — run './scripts/qa-vm-ctl.sh setup' (key/UMask)" >&2
        }
    fi
    echo "qa-vm-ctl: restored $snap"
}

cmd_ssh() {
    local ssh_cmd=()
    while [ $# -gt 0 ]; do
        if [ "$1" = "--" ]; then
            shift
            ssh_cmd=("$@")
            break
        fi
        ssh_cmd+=("$1")
        shift
    done
    if [ -f "$SSH_KEY" ] && key_works; then
        if [ ${#ssh_cmd[@]} -gt 0 ]; then
            exec ssh "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
                -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" "${ssh_cmd[@]}"
        fi
        exec ssh "${SSH_OPTS[@]}" -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
            -p "$SSH_PORT" "$SSH_USER@$SSH_HOST"
    fi
    [ -n "${ETHOS_TEST_PASSWORD:-}" ] || die "no usable SSH key ($SSH_KEY) and ETHOS_TEST_PASSWORD missing"
    need sshpass
    export SSHPASS="$ETHOS_TEST_PASSWORD"
    if [ ${#ssh_cmd[@]} -gt 0 ]; then
        exec sshpass -e ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" "${ssh_cmd[@]}"
    fi
    exec sshpass -e ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" "$SSH_USER@$SSH_HOST"
}

PY="${PYTHON:-$ROOT/.venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3 || true)"
[ -n "${PY:-}" ] && [ -x "$PY" ] || die "python3 not found"
need curl

action_cmd="${1:-status}"
[ $# -gt 0 ] && shift
case "$action_cmd" in
-h | --help | help) ;;
*) guard_qa_vm_host ;;
esac
case "$action_cmd" in
start | stop | restart | restore | setup | install-key) acquire_vm_lock ;;
esac
case "$action_cmd" in
-h | --help | help) usage ;;
status) cmd_status "$@" ;;
health) cmd_health "$@" ;;
preflight) cmd_preflight "$@" ;;
start) cmd_start "$@" ;;
stop) cmd_stop "$@" ;;
restart)
    cmd_stop "$@"
    cmd_start
    ;;
restore) cmd_restore "$@" ;;
setup) cmd_setup "$@" ;;
install-key) cmd_install_key "$@" ;;
ssh) cmd_ssh "$@" ;;
*) die "unknown command: $action_cmd (try --help)" ;;
esac
