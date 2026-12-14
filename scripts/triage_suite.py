#!/usr/bin/env python3
"""Triage a saved `run_tests.py` log.

The runner exits 0 when a test script exits 0 — even if the script printed
`[FAIL]` and merely counted it. Those false PASSes, and the known QA-VM-only
classes, are exactly what a full-suite run has to explain. This script makes
that judgement reproducible.

    .venv/bin/python run_tests.py 2>&1 | tee /tmp/suite.log
    scripts/triage_suite.py /tmp/suite.log
    scripts/triage_suite.py /tmp/suite.log --markdown
    scripts/triage_suite.py /tmp/suite.log --json > /tmp/triage.json

Exit codes: 0 = only known classes and no false PASS, 1 = NEW finding or false
PASS, 2 = unreadable/empty log. `--strict` also fails on every known failure.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

SECTION = re.compile(r"^=== (tests/[^ ]+\.py) ===$")
CHECK = re.compile(r"^\s*\[(PASS|FAIL|ABORT|SKIP)\]\s*(.*)$")
SUMMARY = re.compile(r"^\s*(PASS|SKIP|FAIL)\s+(tests/\S+)\s+\((\d+)s\)$")
COUNT = re.compile(r"^(\d+)/(\d+) test files passed(?:, (\d+) skipped)?$")
TMP_PATH = re.compile(r"(?:^|[\s'\"(])/tmp/")
CWD_HINT = re.compile(r"4004|Invalid working directory|working directory", re.I)
CSP_HINT = re.compile(r"unsafe-eval|EvalError|Content Security Policy|\bCSP\b", re.I)
TIMEOUT_HINT = re.compile(r"TIMEOUT|timed out|TimeoutError", re.I)
JWT_HINT = re.compile(r"JWT|Invalid token|Could not validate credentials|jwt", re.I)
LOGIN_HINT = re.compile(r"login failed|could not log in|config not readable", re.I)
HARDWARE_HINT = re.compile(r"No such device|not supported|amdgpu|nvidia|lsblk|nvme|/dev/sd|USB|GPU", re.I)
DOCKER_HINT = re.compile(r"docker|compose", re.I)
STALE_HINT = re.compile(r"INDEX_DB|no attribute|cannot import name|ModuleNotFoundError", re.I)
FLAKY_HINT = re.compile(r"Connection refused|Connection reset|Broken pipe|temporary", re.I)

SELF_SPAWN = {
    "tests/test_appearance.py",
    "tests/test_gallery_rescan.py",
    "tests/test_security_invariants.py",
    "tests/test_surveillance.py",
}
KNOWN_CLASSES = {
    "csp",
    "host_tmp",
    "cwd_4004",
    "self_spawn",
    "jwt",
    "hardware",
    "docker",
    "stale",
    "timeout",
    "flaky",
}


@dataclass
class Check:
    kind: str
    message: str
    line: int
    cls: str = ""
    hint: str = ""


@dataclass
class Section:
    name: str
    checks: list[Check] = field(default_factory=list)
    status: str | None = None
    seconds: int | None = None

    @property
    def false_pass(self) -> bool:
        return self.status in {None, "PASS"} and any(check.kind in {"FAIL", "ABORT"} for check in self.checks)


def classify(section: Section, check: Check) -> tuple[str, str]:
    message = check.message
    name = section.name
    if CSP_HINT.search(message):
        return "csp", "string eval is blocked by CSP — use tests/ui_wait.py::wait_for_js"
    if CWD_HINT.search(message):
        return "cwd_4004", "host cwd does not exist in the VM — use a remote/guest path"
    if TMP_PATH.search(message):
        return "host_tmp", "host /tmp path leaked to the VM — use RemoteFixtures"
    if TIMEOUT_HINT.search(message):
        return "timeout", "raise --timeout only after checking for a real hang"
    if JWT_HINT.search(message) or (
        "401" in message and name in {"tests/test_gallery.py", "tests/test_packages_qa_ui.py"}
    ):
        return "jwt", "token was minted from the local secret — log in via the API instead"
    if "401" in message and (name in SELF_SPAWN or LOGIN_HINT.search(message)):
        return "self_spawn", "test booted its own server; skip on ETHOS_TEST_BASE and exit 77"
    if name in {"tests/test_health_monitor.py", "tests/test_usb_partition.py", "tests/test_network.py"}:
        return "hardware", "host hardware/QEMU differs — expected on the QA VM"
    if name.startswith("tests/test_docker_") and DOCKER_HINT.search(message):
        return "docker", "docker daemon/image drift on the VM — tracked separately"
    if STALE_HINT.search(message):
        return "stale", "test expects a removed API/constant — update the test, not the product"
    if DOCKER_HINT.search(message) and re.search(r"not found|No such|permission denied", message, re.I):
        return "docker", "docker daemon/image drift on the VM — tracked separately"
    if FLAKY_HINT.search(message):
        return "flaky", "rerun once to confirm; then fix or file a ticket"
    return "new", "unexplained — inspect before accepting the run"


def _to_int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        return 0


def parse(text: str) -> tuple[list[Section], dict[str, int | None]]:
    sections: dict[str, Section] = {}
    current: Section | None = None
    counts: dict[str, int | None] = {"passed": None, "total": None, "skipped": None}
    for number, line in enumerate(text.splitlines(), 1):
        section_match = SECTION.match(line)
        if section_match:
            name = section_match.group(1)
            current = sections.setdefault(name, Section(name))
            continue
        summary_match = SUMMARY.match(line)
        if summary_match:
            name = summary_match.group(2)
            section = sections.setdefault(name, Section(name))
            section.status = summary_match.group(1)
            section.seconds = _to_int(summary_match.group(3))
            continue
        count_match = COUNT.match(line.strip())
        if count_match:
            counts = {
                "passed": _to_int(count_match.group(1)),
                "total": _to_int(count_match.group(2)),
                "skipped": _to_int(count_match.group(3) or "0"),
            }
            continue
        check_match = CHECK.match(line)
        if check_match and current is not None:
            current.checks.append(Check(check_match.group(1), check_match.group(2), number))
    ordered = [sections[name] for name in sorted(sections)]
    for section in ordered:
        for check in section.checks:
            if check.kind in {"FAIL", "ABORT"}:
                check.cls, check.hint = classify(section, check)
    return ordered, counts


def _failures(sections: list[Section]) -> list[tuple[Section, Check]]:
    rows: list[tuple[Section, Check]] = []
    for section in sections:
        for check in section.checks:
            if check.kind in {"FAIL", "ABORT"}:
                rows.append((section, check))
    return rows


def _render_text(sections: list[Section], counts: dict[str, int | None]) -> str:
    total = counts["total"] or len(sections)
    passed = counts["passed"] if counts["passed"] is not None else "?"
    skipped = counts["skipped"] or 0
    lines = [
        f"run_tests: {passed}/{total} files passed, {skipped} skipped, "
        f"{total - (counts['passed'] or 0) - skipped if isinstance(passed, int) else '?'} not passed"
    ]
    rows = _failures(sections)
    false_passes = [section for section in sections if section.false_pass]
    for section in false_passes:
        for check in section.checks:
            if check.kind in {"FAIL", "ABORT"}:
                lines.append(
                    f"  FALSE PASS  {section.name}:{check.line}  [{check.kind}] {check.message}  ({check.cls})"
                )
    for section, check in rows:
        if section.false_pass:
            continue
        lines.append(
            f"  KNOWN       {section.name}:{check.line}  [{check.kind}] {check.message}  ({check.cls})"
            if check.cls != "new"
            else f"  NEW         {section.name}:{check.line}  [{check.kind}] {check.message}"
        )
    # Summary-only failures (the runner said FAIL but the script printed no bracket line).
    for section in sections:
        if section.status == "FAIL" and not any(check.kind in {"FAIL", "ABORT"} for check in section.checks):
            lines.append(f"  NEW         {section.name}  summary=FAIL without a [FAIL] line")
    by_class: dict[str, int] = {}
    for _section, check in rows:
        by_class[check.cls] = by_class.get(check.cls, 0) + 1
    if by_class:
        lines.append("  classes: " + ", ".join(f"{name}={count}" for name, count in sorted(by_class.items())))
    false_pass_checks = sum(
        1 for section in false_passes for check in section.checks if check.kind in {"FAIL", "ABORT"}
    )
    new_count = sum(1 for section, check in rows if check.cls == "new" and not section.false_pass)
    new_count += sum(
        1
        for section in sections
        if section.status == "FAIL" and not any(check.kind in {"FAIL", "ABORT"} for check in section.checks)
    )
    known = len(rows) - new_count - false_pass_checks
    lines.append(f"  false PASS: {len(false_passes)}  NEW: {new_count}  known: {known}")
    return "\n".join(lines)


def _render_markdown(sections: list[Section], counts: dict[str, int | None]) -> str:
    lines = [
        f"**run_tests:** {counts['passed']}/{counts['total']} files passed, {counts['skipped'] or 0} skipped",
        "",
        "| Result | File | Class | Detail |",
        "|---|---|---|---|",
    ]
    for section in sections:
        for check in section.checks:
            if check.kind not in {"FAIL", "ABORT"}:
                continue
            result = "FALSE PASS" if section.false_pass else ("NEW" if check.cls == "new" else "known")
            detail = check.message.replace("|", "\\|")[:160]
            lines.append(f"| {result} | `{section.name}` | `{check.cls}` | {detail} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Triage a run_tests.py log.")
    parser.add_argument("log", type=Path, help="saved run_tests.py output")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--markdown", action="store_true", help="Markdown table for a QA report")
    parser.add_argument("--strict", action="store_true", help="fail on known failures too")
    parser.add_argument("--allow-false-pass", action="store_true", help="report but do not fail on a false PASS")
    args = parser.parse_args()

    try:
        text = args.log.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"FAIL: cannot read {args.log}: {exc}", file=sys.stderr)
        return 2
    if "test files passed" not in text and "=== tests/" not in text:
        print(f"FAIL: {args.log} does not look like a run_tests.py log", file=sys.stderr)
        return 2

    sections, counts = parse(text)
    rows = _failures(sections)
    false_passes = [section for section in sections if section.false_pass]
    new_count = sum(1 for section, check in rows if check.cls == "new" and not section.false_pass)
    summary_only_fail = [
        section
        for section in sections
        if section.status == "FAIL" and not any(check.kind in {"FAIL", "ABORT"} for check in section.checks)
    ]
    new_count += len(summary_only_fail)

    if args.json:
        print(
            json.dumps(
                {
                    "counts": counts,
                    "sections": [asdict(section) for section in sections],
                    "false_pass": [section.name for section in false_passes],
                    "new": new_count,
                    "known": len(rows)
                    - new_count
                    - sum(1 for section in false_passes for check in section.checks if check.kind in {"FAIL", "ABORT"}),
                },
                indent=2,
            )
        )
    elif args.markdown:
        print(_render_markdown(sections, counts))
    else:
        print(_render_text(sections, counts))

    if new_count:
        print(f"FAIL: {new_count} unexplained failure(s)", file=sys.stderr)
        return 1
    if false_passes and not args.allow_false_pass:
        print(
            f"FAIL: {len(false_passes)} false PASS file(s) — a [FAIL] was hidden by exit 0",
            file=sys.stderr,
        )
        return 1
    if args.strict and rows:
        print(f"FAIL: {len(rows)} known failure(s) (--strict)", file=sys.stderr)
        return 1
    print("OK: no false PASS and no unexplained failures", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
