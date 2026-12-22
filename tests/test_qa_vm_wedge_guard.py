#!/usr/bin/env python3
"""Regression tests for the QA VM wedge guard (issue #341).

The guard detects the documented #332 wedge signature (VMM running + guest API
000 + SSH banner stall) and auto-restores via qa-vm-ctl.sh. Every probe here is
answered from QA_WEDGE_MOCK_* env injection and the restore step goes to a fake
qa-vm-ctl.sh, so no real VM, VMM or wedge is needed — the tests are portable
across host and QA VM.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "qa-vm-wedge-guard.sh"
QA_RUN = ROOT / "scripts" / "qa-vm-run.sh"

FAKE_CTL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_CTL_CALLS"
if [ "$1" = "restore" ] && [ "${FAKE_CTL_RESTORE_RC:-0}" != "0" ]; then
    exit "$FAKE_CTL_RESTORE_RC"
fi
exit 0
"""


def _run_guard(args: list[str], mocks: dict[str, str], tmp: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Isolate from the real credentials file and any ambient wedge state.
    env["ETHOS_TEST_ENV_FILE"] = str(tmp / "does-not-exist.env")
    for key in (
        "QA_WEDGE_MOCK_VMM_STATE",
        "QA_WEDGE_MOCK_API_CODE",
        "QA_WEDGE_MOCK_SSH_BANNER",
        "QA_WEDGE_MOCK_CTL",
    ):
        env.pop(key, None)
    env.update(mocks)
    return subprocess.run(
        ["bash", str(GUARD), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def main() -> int:
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"  [PASS] {name}")
        else:
            print(f"  [FAIL] {name}: {detail}")
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="ethos-wedge-guard-") as raw:
        tmp = Path(raw)
        fake_ctl = tmp / "fake-ctl.sh"
        fake_ctl.write_text(FAKE_CTL, encoding="utf-8")
        fake_ctl.chmod(0o755)
        calls = tmp / "ctl-calls.txt"

        # Syntax of every touched script.
        for script in (GUARD, QA_RUN):
            result = subprocess.run(["bash", "-n", str(script)], cwd=ROOT, capture_output=True, text=True, timeout=30)
            check(f"bash -n {script.name}", result.returncode == 0, result.stderr)

        base_mocks = {
            "QA_WEDGE_MOCK_VMM_STATE": "running",
            "QA_WEDGE_MOCK_API_CODE": "000",
            "QA_WEDGE_MOCK_SSH_BANNER": "stall",
            "QA_WEDGE_POLL_INTERVAL": "0",
        }

        # 1. check detects the full wedge signature (exit 3) and logs evidence.
        log = tmp / "guard.log"
        result = _run_guard(["check", "--retries", "1", "--log", str(log)], dict(base_mocks), tmp)
        check("check exits 3 on the wedge signature", result.returncode == 3, result.stdout + result.stderr)
        check("check reports the verdict", "VERDICT wedge" in result.stdout, result.stdout)
        logged = log.read_text(encoding="utf-8") if log.exists() else ""
        check(
            "evidence lines carry timestamps",
            bool(re.search(r"qa-vm-wedge-guard \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z PROBE", logged)),
            logged,
        )

        # 2. Healthy VM → exit 0, no wedge verdict.
        healthy = dict(base_mocks, QA_WEDGE_MOCK_API_CODE="401", QA_WEDGE_MOCK_SSH_BANNER="ok")
        result = _run_guard(["check", "--retries", "1", "--log", str(tmp / "h.log")], healthy, tmp)
        check("check exits 0 on a healthy VM", result.returncode == 0, result.stdout + result.stderr)
        check("healthy verdict logged", "VERDICT healthy" in result.stdout, result.stdout)

        # 3. Partial signatures are NOT the wedge: API down but SSH fine, or VM stopped.
        partial_api = dict(base_mocks, QA_WEDGE_MOCK_SSH_BANNER="ok")
        result = _run_guard(["check", "--retries", "1"], partial_api, tmp)
        check("API-down + SSH-ok is not a wedge", result.returncode == 0, result.stdout + result.stderr)

        stopped = dict(base_mocks, QA_WEDGE_MOCK_VMM_STATE="stopped")
        result = _run_guard(["check", "--retries", "1"], stopped, tmp)
        check("stopped VM is not a wedge", result.returncode == 0, result.stdout + result.stderr)

        # 4. Default confirmation needs 2 consecutive signature rounds.
        result = _run_guard(["check", "--retries", "2", "--log", str(tmp / "r2.log")], base_mocks, tmp)
        check("two signature rounds confirm the wedge", result.returncode == 3, result.stdout + result.stderr)
        logged2 = (tmp / "r2.log").read_text(encoding="utf-8") if (tmp / "r2.log").exists() else ""
        check(
            "both rounds are logged",
            "round 1/2" in logged2 and "round 2/2" in logged2,
            logged2,
        )

        # 5. guard triggers restore + health re-check through qa-vm-ctl.sh.
        calls.write_text("", encoding="utf-8")
        result = _run_guard(
            ["guard", "--retries", "1", "--log", str(tmp / "g.log")],
            dict(base_mocks, QA_WEDGE_MOCK_CTL=str(fake_ctl), FAKE_CTL_CALLS=str(calls)),
            tmp,
        )
        check("guard recovers from the wedge", result.returncode == 0, result.stdout + result.stderr)
        call_log = calls.read_text(encoding="utf-8")
        check("guard called ctl restore", "restore" in call_log, call_log)
        check("guard re-checked health via ctl", "health --wait" in call_log, call_log)
        glog = (tmp / "g.log").read_text(encoding="utf-8") if (tmp / "g.log").exists() else ""
        check(
            "detection + recovery timestamps logged",
            "WEDGE DETECTED" in glog and "RECOVERY restore_rc=0 health_rc=0" in glog,
            glog,
        )

        # 6. guard reports failure when the restore itself fails (exit code not masked).
        calls.write_text("", encoding="utf-8")
        result = _run_guard(
            ["guard", "--retries", "1", "--log", str(tmp / "g2.log")],
            dict(
                base_mocks,
                QA_WEDGE_MOCK_CTL=str(fake_ctl),
                FAKE_CTL_CALLS=str(calls),
                FAKE_CTL_RESTORE_RC="7",
            ),
            tmp,
        )
        check("guard exits 1 when restore fails", result.returncode == 1, result.stdout + result.stderr)
        glog2 = (tmp / "g2.log").read_text(encoding="utf-8") if (tmp / "g2.log").exists() else ""
        check("failed recovery is logged", "RECOVERY restore_rc=7" in glog2, glog2)

        # 7. --dry-run never restores, even on a confirmed wedge.
        calls.write_text("", encoding="utf-8")
        result = _run_guard(
            ["--dry-run", "--retries", "1"],
            dict(base_mocks, QA_WEDGE_MOCK_CTL=str(fake_ctl), FAKE_CTL_CALLS=str(calls)),
            tmp,
        )
        check("--dry-run reports the wedge like check", result.returncode == 3, result.stdout + result.stderr)
        check("--dry-run never calls ctl", calls.read_text(encoding="utf-8").strip() == "", calls.read_text())

        # 8. Hygiene: no sshpass -p, bounded polling only, hooks wired into qa-vm-run.
        guard_src = GUARD.read_text(encoding="utf-8")
        check("guard never uses sshpass -p", "sshpass -p" not in guard_src, "sshpass -p found")
        run_src = QA_RUN.read_text(encoding="utf-8")
        check(
            "qa-vm-run wires the wedge guard into startup + post-run",
            "run_wedge_guard check" in run_src and "Post-run wedge check" in run_src,
            "missing wedge guard hooks in qa-vm-run.sh",
        )
        check(
            "qa-vm-run releases the QA VM lock around restore",
            "flock -u 9" in run_src and "run_wedge_guard" in run_src,
            "missing lock release around wedge guard",
        )

    if failures:
        print(f"\n{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("\nAll wedge-guard checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
