#!/usr/bin/env python3
"""Pyright regression gate (epic #901, baseline tracked per area).

`pyrightconfig.json` existed but nothing enforced it (#489): the CI step was
informational (`continue-on-error`), so new type errors landed unnoticed, while
a hard `errorCount == 0` gate would have been permanently red on the 308
pre-existing errors (ruff.toml: a permanently red linter is ignored).

This gate closes the hole without a red CI: the baseline lives in
`pyright-baseline.json` *per area* (`backend`, `scripts`, `tests`) and the gate
fails when any area grows. Burn-down tickets lower the baseline in the same
commit they fix the errors (`--update`); once the baseline reaches 0 the gate
is fully blocking.

Usage:
    scripts/pyright_gate.py            # check against the baseline
    scripts/pyright_gate.py --update   # rewrite the baseline from this run
    scripts/pyright_gate.py --json     # machine-readable summary (for tickets)

pyright itself is run in the project venv (`pyrightconfig.json` -> `.venv`).
`--pythonpath` is always passed explicitly: a stale `.venv/pyvenv.cfg` (e.g.
says 3.12 while the packages live in python3.14) otherwise makes pyright miss
every third-party import and inflate the count (~754 instead of ~308).
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "pyright-baseline.json"
AREAS = ("backend", "scripts", "tests")


def _pyright_bin() -> tuple[list[str], str]:
    """Return (command prefix, pythonpath) for the pyright run."""
    venv = ROOT / ".venv"
    venv_py = venv / "bin" / "python"
    venv_pyright = venv / "bin" / "pyright"
    pythonpath = str(venv_py) if venv_py.exists() else sys.executable
    if venv_pyright.exists():
        return [str(venv_pyright)], pythonpath
    return (
        [str(Path(pythonpath).parent / "pyright")] if (Path(pythonpath).parent / "pyright").exists() else ["pyright"],
        pythonpath,
    )


def _area(rel_posix: str) -> str:
    head = rel_posix.split("/", 1)[0]
    return head if head in AREAS else "other"


def run_pyright() -> dict:
    cmd, pythonpath = _pyright_bin()
    cmd = [*cmd, "--pythonpath", pythonpath, "--outputjson"]
    print(f"pyright_gate: {' '.join(cmd)}", flush=True)
    # pyright runs on Node; its default V8 heap (~1 GB) is exhausted by the
    # full-repo analysis now that the test suite has grown. Give it room
    # (CI job containers are sized for this in the runner config).
    env = os.environ.copy()
    node_options = env.get("NODE_OPTIONS", "")
    if "--max-old-space-size" not in node_options:
        env["NODE_OPTIONS"] = f"{node_options} --max-old-space-size=3072".strip()
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=900, env=env)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pyright crashed: no JSON to grade
        sys.stderr.write(f"pyright_gate: pyright produced no JSON report ({exc})\n")
        sys.stderr.write(proc.stdout[-2000:] + "\n" + proc.stderr[-2000:] + "\n")
        raise SystemExit(2) from exc


def summarize(report: dict) -> dict:
    counts: collections.Counter[str] = collections.Counter()
    rules: collections.Counter[str] = collections.Counter()
    files: set[str] = set()
    for diag in report.get("generalDiagnostics", []):
        if diag.get("severity") != "error":
            continue
        rel = os.path.relpath(diag["file"], ROOT).replace(os.sep, "/")
        counts[_area(rel)] += 1
        rules[diag.get("rule") or "unknown"] += 1
        files.add(rel)
    summary = report.get("summary", {})
    return {
        "areas": {area: counts.get(area, 0) for area in (*AREAS, "other")},
        "total": sum(counts.values()),
        "warnings": summary.get("warningCount", 0),
        "files_analyzed": summary.get("filesAnalyzed", 0),
        "files_with_errors": len(files),
        "top_rules": rules.most_common(6),
    }


def load_baseline() -> dict:
    try:
        return json.loads(BASELINE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"areas": {}}
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"pyright_gate: {BASELINE.name} is not valid JSON: {exc}\n")
        raise SystemExit(2) from exc


def write_baseline(cur: dict, note: str) -> None:
    data = {
        "_comment": (
            "Baseline for scripts/pyright_gate.py (epic #901). Per-area error counts "
            "measured with .venv/bin/pyright --pythonpath .venv/bin/python. Lower a "
            "number in the same commit that fixes the errors "
            "(scripts/pyright_gate.py --update); never raise it to make CI pass."
        ),
        "measured": datetime.date.today().isoformat(),
        "errors": dict(cur["areas"]),
        "total": cur["total"],
        "note": note,
    }
    BASELINE.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def compare(cur: dict, base: dict) -> tuple[list[tuple[str, int, int, int]], list[str]]:
    """Return per-area rows and the list of areas that grew above the baseline."""
    base_areas = base.get("areas") or base.get("errors") or {}
    rows: list[tuple[str, int, int, int]] = []
    regressions: list[str] = []
    for area in (*AREAS, "other"):
        now = int(cur["areas"].get(area, 0))
        allowed = int(base_areas.get(area, 0))
        delta = now - allowed
        rows.append((area, now, allowed, delta))
        if delta > 0:
            regressions.append(f"{area} +{delta} ({allowed} -> {now})")
    return rows, regressions


def main() -> int:
    parser = argparse.ArgumentParser(description="Pyright regression gate (#901)")
    parser.add_argument("--update", action="store_true", help="rewrite pyright-baseline.json from this run")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument("--note", default="", help="note stored with --update")
    args = parser.parse_args()

    cur = summarize(run_pyright())

    if args.json:
        print(json.dumps(cur, indent=2))
    else:
        print(
            f"pyright: {cur['total']} errors, {cur['warnings']} warnings, "
            f"{cur['files_analyzed']} files analyzed "
            f"({cur['files_with_errors']} files with errors)"
        )
        if cur["top_rules"]:
            print("top rules: " + ", ".join(f"{rule}={n}" for rule, n in cur["top_rules"]))

    if args.update:
        write_baseline(cur, args.note)
        print(f"pyright_gate: wrote {BASELINE.name} (errors={cur['areas']}, total={cur['total']})")
        return 0

    base = load_baseline()
    base_areas = base.get("areas") or base.get("errors") or {}
    base_total = base.get("total")
    if base_total is None:
        base_total = sum(int(v) for v in base_areas.values())

    print("area      current  baseline  delta")
    rows, regressions = compare(cur, base)
    for area, now, allowed, delta in rows:
        print(f"{area:<9} {now:>8} {allowed:>9} {delta:>+6}")
    total_delta = cur["total"] - base_total
    print(f"{'total':<9} {cur['total']:>8} {base_total:>9} {total_delta:>+6}")

    if regressions:
        sys.stderr.write(
            "pyright_gate: FAIL — type errors grew above the baseline (#901): " + "; ".join(regressions) + "\n"
            "Fix the new errors, or if a fix lowered another area's count lower its "
            "number in pyright-baseline.json in the same commit.\n"
        )
        return 1
    if cur["total"] == 0:
        print("pyright_gate: OK — baseline is 0, this gate is now fully blocking")
    else:
        print(
            f"pyright_gate: OK — {cur['total']} errors left to burn down (see epic #901), regression budget respected"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
