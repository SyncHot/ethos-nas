#!/usr/bin/env python3
"""Tests for the test-portability guard and the suite triage script."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "check_test_portability.py"
TRIAGE = ROOT / "scripts" / "triage_suite.py"
QA_RUN = ROOT / "scripts" / "qa-vm-run.sh"
QA_CTL = ROOT / "scripts" / "qa-vm-ctl.sh"


def _run_cmd(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)


DIRTY = """
import jwt
def main():
    page.wait_for_function("() => true")
    token = jwt.encode({}, settings.JWT_SECRET)
    client.get("/tmp/host-only")
    client.post("/api/auth/login", json={"username": "qa"})
    gallery.INDEX_DB = "stale"
    print("[SKIP] not on this host")
    return 0
def remote():
    if os.environ.get("ETHOS_TEST_BASE"):
        return 0
    subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.main:app"])
"""


def _run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def main() -> int:
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"  [PASS] {name}")
        else:
            print(f"  [FAIL] {name}: {detail}")
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="ethos-tooling-") as raw:
        tmp = Path(raw)
        tests = tmp / "tests"
        tests.mkdir()
        sample = tests / "test_sample.py"
        sample.write_text(DIRTY, encoding="utf-8")

        result = _run(GUARD, "--root", str(tmp), "--no-baseline")
        check("guard exits 1 on violations", result.returncode == 1, result.stderr)
        for rule in ("TP001", "TP002", "TP003", "TP004", "TP005", "TP006"):
            check(f"guard reports {rule}", rule in result.stdout, result.stdout)

        clean = tests / "test_clean.py"
        clean.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        result = _run(GUARD, "--root", str(tmp), str(clean), "--no-baseline")
        check("guard exits 0 on a clean file", result.returncode == 0, result.stderr)

        env_default = tests / "test_env_default.py"
        env_default.write_text(
            'import os\nDATA = os.environ.get("ETHOS_DATA_DIR", "/tmp/ethos-default")\n',
            encoding="utf-8",
        )
        result = _run(GUARD, "--root", str(tmp), str(env_default), "--no-baseline")
        check("env default /tmp is not an HTTP TP004 finding", result.returncode == 0, result.stdout)

        baseline = tmp / "baseline.txt"
        result = _run(GUARD, "--root", str(tmp), "--baseline", str(baseline), "--update-baseline")
        check("baseline writes cleanly", result.returncode == 0, result.stderr)
        result = _run(GUARD, "--root", str(tmp), "--baseline", str(baseline))
        check("baseline suppresses known occurrences", result.returncode == 0, result.stderr)

        sample.write_text(
            DIRTY.replace(
                '    page.wait_for_function("() => true")',
                '    page.wait_for_function("() => true")\n    page.wait_for_function("() => 2")',
            ),
            encoding="utf-8",
        )
        result = _run(GUARD, "--root", str(tmp), "--baseline", str(baseline))
        check("baseline does not hide a new occurrence", result.returncode == 1, result.stderr)
        check("only the new occurrence is reported", "TP001" in result.stdout, result.stdout)
        check("unchanged rules stay quiet", "TP005" not in result.stdout, result.stdout)

        result = _run(GUARD, "--root", str(tmp), "--baseline", str(baseline), "--strict")
        check("--strict ignores the baseline", result.returncode == 1, result.stderr)

        log = tmp / "suite.log"
        log.write_text(
            "\n".join(
                [
                    "=== tests/test_false.py ===",
                    "  [FAIL] A1 hidden by exit 0",
                    "=== tests/test_host.py ===",
                    "  [FAIL] A1 /tmp/ethos-host-only missing on VM",
                    "=== tests/test_new.py ===",
                    "  [FAIL] A1 boom",
                    "=" * 60,
                    "1/3 test files passed",
                    "  PASS  tests/test_false.py  (1s)",
                    "  FAIL  tests/test_host.py  (2s)",
                    "  FAIL  tests/test_new.py  (3s)",
                ]
            ),
            encoding="utf-8",
        )
        result = _run(TRIAGE, str(log))
        check("triage exits 1 on NEW", result.returncode == 1, result.stderr)
        check("triage flags a false PASS", "FALSE PASS" in result.stdout, result.stdout)
        check("triage classifies host /tmp", "host_tmp" in result.stdout, result.stdout)
        check("triage marks unknown as NEW", "NEW         tests/test_new.py" in result.stdout, result.stdout)

        result = _run(TRIAGE, str(log), "--json")
        report = json.loads(result.stdout)
        check("triage --json is valid", report["new"] == 1, result.stdout)
        check("triage --json lists the false pass", report["false_pass"] == ["tests/test_false.py"])

        known = tmp / "known.log"
        known.write_text(
            "\n".join(
                [
                    "=== tests/test_host.py ===",
                    "  [FAIL] A1 /tmp/ethos-host-only missing on VM",
                    "=== tests/test_cwd.py ===",
                    "  [FAIL] A1 Invalid working directory 4004",
                    "=" * 60,
                    "0/2 test files passed",
                    "  FAIL  tests/test_host.py  (1s)",
                    "  FAIL  tests/test_cwd.py  (2s)",
                ]
            ),
            encoding="utf-8",
        )
        result = _run(TRIAGE, str(known))
        check("triage tolerates known classes", result.returncode == 0, result.stderr)
        result = _run(TRIAGE, str(known), "--strict")
        check("triage --strict fails on known classes", result.returncode == 1, result.stderr)

        for script in (QA_RUN, QA_CTL):
            result = _run_cmd(["bash", "-n", str(script)])
            check(f"bash -n {script.name}", result.returncode == 0, result.stderr)

        result = _run_cmd([str(QA_RUN), "--filter", "auth", "--print-filters"])
        check("qa-vm-run --print-filters works without VM/env", result.returncode == 0, result.stderr)
        check("qa-vm-run keeps explicit --filter", "auth" in result.stdout.split(), result.stdout)

        result = _run_cmd([str(QA_RUN), "--help"])
        check(
            "qa-vm-run help lists new flags",
            all(flag in result.stdout for flag in ("--changed", "--no-restart", "--print-filters")),
            result.stdout,
        )
        run_source = QA_RUN.read_text(encoding="utf-8")
        check(
            "qa-vm-run default timeout matches run_tests (900s)",
            'TIMEOUT="${ETHOS_QA_TIMEOUT:-900}"' in run_source,
            "default per-test timeout drifted from 900",
        )
        check(
            "qa-vm-run serializes QA VM runs with flock",
            "flock" in run_source and "/tmp/ethos-qa-vm.lock" in run_source,
            "missing QA VM run lock",
        )
        check(
            "qa-vm-run configurable API restart wait",
            "QA_VM_API_WAIT:-180" in run_source,
            "missing longer API wait",
        )

        check(
            "qa-vm-run polls with bounded 5s default",
            "QA_VM_POLL_INTERVAL:-5" in run_source and "wait_healthy" in run_source and "VERSION_WAIT" in run_source,
            "missing bounded 5s API polling",
        )
        # Issue #373: the ethos-packages level-1 gate path must exist and emit
        # the same "N/M test files passed" summary the orchestrator recognizes.
        check(
            "qa-vm-run help documents --repo (#373)",
            "--repo" in result.stdout and "ethos-packages" in result.stdout,
            "missing --repo docs in qa-vm-run help",
        )
        check(
            "qa-vm-run packages gate emits the orchestrator summary (#373)",
            "run_packages_gate" in run_source
            and "ethos-packages" in run_source
            and "validate_repo.py" in run_source
            and "test files passed" in run_source
            and "tests/test_compat.py" in run_source,
            "missing ethos-packages level-1 gate path",
        )
        # Issue #216: the packages gate must also run the host-side browser
        # smoke for the highest-risk package frontend — the VM guest has no
        # Playwright/Chromium, so the smoke boots an isolated EthOS instance
        # from the host checkout (ethos-packages tests/test_photos_browser_smoke.py).
        check(
            "qa-vm-run packages gate runs the host browser smoke (#216)",
            "test_photos_browser_smoke.py" in run_source and "Browser smoke (host)" in run_source,
            "missing host-side browser smoke step in run_packages_gate",
        )
        # ethos-packages#214: node-dependent behavioral/XSS tests must not skip
        # silently in the level-1 gate — provisioning installs node and the
        # packages gate prints a NOTICE when it is missing at run time.
        check(
            "qa-vm-run packages gate notices missing node (#214)",
            "NOTICE: node is missing on the QA VM" in run_source,
            "missing node-missing NOTICE in run_packages_gate",
        )
        ctl_source = QA_CTL.read_text(encoding="utf-8")
        check(
            "qa-vm-ctl setup installs node for the packages gate (#214)",
            "apt-get install -y -qq nodejs" in ctl_source and "ensuring node is installed" in ctl_source,
            "missing node install step in qa-vm-ctl.sh setup",
        )
        check(
            "qa-vm-ctl serializes lifecycle actions and polls every 5s",
            all(
                token in ctl_source
                for token in ("flock", "/tmp/ethos-qa-vm.lock", "QA_VM_POLL_INTERVAL:-5", "acquire_vm_lock")
            ),
            "missing QA VM ctl lock or polling",
        )
        # Issue #226: the credentials env file must be sourced BEFORE the
        # QA_VM_ID / QA_VM_SNAPSHOT_DIR / QA_VM_DISK defaults are resolved, and
        # both helpers must refuse to run on a host that is not 192.168.50.119
        # when their targets are localhost/127.0.0.1.
        env_source_pos = ctl_source.find('. "$ENV_FILE"')
        vm_id_pos = ctl_source.find('VM_ID="${QA_VM_ID')
        snap_pos = ctl_source.find('SNAP_DIR="${QA_VM_SNAPSHOT_DIR')
        check(
            "qa-vm-ctl sources the env file before resolving VM_ID/SNAP_DIR (#226)",
            0 <= env_source_pos < vm_id_pos < snap_pos,
            "env file must be sourced before QA_VM_ID/QA_VM_SNAPSHOT_DIR defaults are resolved",
        )
        check(
            "qa-vm-ctl guards against non-.119 hosts (#226)",
            "guard_qa_vm_host" in ctl_source and "exists only on qwen4 192.168.50.119" in ctl_source,
            "missing host guard in qa-vm-ctl.sh",
        )
        check(
            "qa-vm-run guards against non-.119 hosts (#226)",
            "exists only on qwen4 192.168.50.119" in run_source and "refusing to touch a local VMM" in run_source,
            "missing host guard in qa-vm-run.sh",
        )
        run_tests_source = (ROOT / "run_tests.py").read_text(encoding="utf-8")
        check(
            "run_tests polls an external instance before failing",
            "ETHOS_TEST_READY_TIMEOUT" in run_tests_source and "_wait_upstream" in run_tests_source,
            "run_tests still fails on the first /api/system/status miss",
        )
        wait_source = (ROOT / "tests" / "wait_utils.py").read_text(encoding="utf-8")
        check(
            "test wait helpers default to 5s polling",
            'ETHOS_TEST_POLL_SECONDS", "5"' in wait_source and "def retry_call" in wait_source,
            "missing bounded test polling helper",
        )

        result = _run_cmd([str(QA_CTL), "--help"])
        check(
            "qa-vm-ctl help lists lifecycle commands",
            all(word in result.stdout for word in ("status", "restore", "ssh", "install-key", "preflight")),
            result.stdout,
        )
        # Issue #329: host memory pressure on qwen4 stalls the QA VM guest during
        # heavy docker I/O — preflight must check VM health and host PSI/memory.
        check(
            "qa-vm-ctl preflight checks host memory pressure (#329)",
            "cmd_preflight" in ctl_source
            and "/proc/pressure/memory" in ctl_source
            and "preflight) cmd_preflight" in ctl_source,
            "missing host-pressure preflight",
        )

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nall test-tooling checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
