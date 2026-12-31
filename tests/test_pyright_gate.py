#!/usr/bin/env python3
"""Guard: the pyright gate is a real gate, not an informational step (#901).

The repo carries a pyright baseline (308 errors at adoption, epic #901) that is
burnt down ticket by ticket. This test locks the *mechanism* in place so it
cannot silently rot back into a decorative step:

* both CI workflows (Forgejo + GitHub) run ``scripts/pyright_gate.py``;
* the pyright step has no ``continue-on-error: true``;
* ``pyright-baseline.json`` is valid, per-area and its total matches the sum;
* ``compare()`` flags a regression in any single area, even when the total is
  unchanged (a fix in tests must not pay for a new backend error).

Standalone script (no pytest needed), run via ``scripts/ci_fast.sh``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "pyright_gate.py"
BASELINE = ROOT / "pyright-baseline.json"
WORKFLOWS = [
    ROOT / ".forgejo" / "workflows" / "ci.yml",
    ROOT / ".github" / "workflows" / "ci.yml",
]
AREAS = ("backend", "scripts", "tests")


def _load_gate():
    spec = importlib.util.spec_from_file_location("pyright_gate", GATE)
    assert spec and spec.loader, "scripts/pyright_gate.py cannot be imported"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pyright_steps(text: str) -> list[str]:
    """Return the YAML block of every step whose name mentions pyright."""
    blocks: list[str] = []
    current: list[str] | None = None
    for line in text.splitlines():
        is_step = line.lstrip().startswith("- name:")
        if is_step:
            if current is not None:
                blocks.append("\n".join(current))
            current = [line] if "pyright" in line.lower() else None
        elif current is not None:
            # A non-indented, non-blank line ends the step's YAML block.
            if line.strip() and not line.startswith(" "):
                blocks.append("\n".join(current))
                current = None
            else:
                current.append(line)
    if current is not None:
        blocks.append("\n".join(current))
    return blocks


def main() -> int:
    failures: list[str] = []

    if not GATE.exists():
        failures.append("scripts/pyright_gate.py is missing")
    if not BASELINE.exists():
        failures.append("pyright-baseline.json is missing")
    else:
        base = json.loads(BASELINE.read_text(encoding="utf-8"))
        areas = base.get("errors") or base.get("areas") or {}
        missing = [a for a in AREAS if a not in areas]
        if missing:
            failures.append(f"pyright-baseline.json lacks areas: {', '.join(missing)}")
        elif base.get("total") != sum(int(v) for v in areas.values()):
            failures.append(
                f"pyright-baseline.json total={base.get('total')} != sum(areas)="
                f"{sum(int(v) for v in areas.values())}"
            )

    for wf in WORKFLOWS:
        if not wf.exists():
            failures.append(f"{wf.relative_to(ROOT)} is missing")
            continue
        blocks = _pyright_steps(wf.read_text(encoding="utf-8"))
        rel = wf.relative_to(ROOT)
        if not blocks:
            failures.append(f"{rel}: no pyright step found")
            continue
        for block in blocks:
            name = block.splitlines()[0].strip()
            if "continue-on-error" in block:
                failures.append(f"{rel}: {name} still sets continue-on-error")
            if "scripts/pyright_gate.py" not in block:
                failures.append(f"{rel}: {name} does not run scripts/pyright_gate.py")

    if GATE.exists():
        gate = _load_gate()
        report = {
            "summary": {"warningCount": 0, "filesAnalyzed": 3},
            "generalDiagnostics": [
                {"severity": "error", "file": str(ROOT / "backend" / "a.py"), "rule": "reportReturnType"},
                {"severity": "error", "file": str(ROOT / "backend" / "a.py"), "rule": "reportReturnType"},
                {"severity": "error", "file": str(ROOT / "tests" / "t.py"), "rule": "reportArgumentType"},
                {"severity": "warning", "file": str(ROOT / "tests" / "t.py"), "rule": "reportUnusedImport"},
            ],
        }
        cur = gate.summarize(report)
        if cur["areas"] != {"backend": 2, "scripts": 0, "tests": 1, "other": 0} or cur["total"] != 3:
            failures.append(f"summarize() mis-counts areas: {cur['areas']} total={cur['total']}")

        # Regression inside one area is caught even when the total is flat.
        rows, regressions = gate.compare(
            cur, {"errors": {"backend": 2, "scripts": 0, "tests": 0}, "total": 2}
        )
        if len(regressions) != 1 or not regressions[0].startswith("tests +1"):
            failures.append(f"compare() missed the tests regression: {regressions}")
        # Coming in under the baseline everywhere is not a failure.
        _rows, regressions = gate.compare(
            cur, {"errors": {"backend": 5, "scripts": 0, "tests": 5}, "total": 10}
        )
        if regressions:
            failures.append(f"compare() flagged an improvement: {regressions}")

    if failures:
        print(f"\n{len(failures)} check(s) failed:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("pyright gate OK — workflows run the gate (no continue-on-error), baseline is consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
