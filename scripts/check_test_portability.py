#!/usr/bin/env python3
"""Static audit for tests that only pass on the developer's host.

The QA VM runs the same suite against a remote instance. Tests that evaluate
strings in the browser, boot their own server, mint JWTs from the local secret
or touch host paths fail there for reasons unrelated to the product. This guard
turns the `test-vm-portability` skill's rules into a cheap check.

    scripts/check_test_portability.py                 # new findings only
    scripts/check_test_portability.py --strict        # show/exit on all findings
    scripts/check_test_portability.py --update-baseline
    scripts/check_test_portability.py --format github # CI annotations

Exit codes: 0 = no new findings, 1 = new findings, 2 = usage/read error.

Baseline keys are `path:RULE`, deliberately coarse: moving a known finding to
another line must not require a baseline refresh, but a new rule in the same
file must. Regenerate only after fixing or consciously accepting a finding.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path

RULES = {
    "TP001": "string wait_for_function needs eval; use tests/ui_wait.py::wait_for_js",
    "TP002": "self-spawned server must skip on ETHOS_TEST_BASE and exit 77",
    "TP003": "do not mint JWTs from the local secret in a remote-capable test",
    "TP004": "host /tmp path passed to HTTP; write it through RemoteFixtures",
    "TP005": "INDEX_DB monkeypatch is stale; pass gallery._db_connect(tmp/index.db)",
    "TP006": "skip path returns 0; return 77 so run_tests.py reports SKIP",
}

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "request"}
SKIP_PRINT = "[SKIP]"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str
    fingerprint: str

    @property
    def key(self) -> str:
        return f"{self.path}:{self.rule}:{self.fingerprint}"


def _literal_prefix(node: ast.AST | None) -> str:
    """Best-effort text for a constant or f-string node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    return ""


def _has_string(node: ast.AST, needle: str) -> bool:
    return any(
        isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value == needle
        for child in ast.walk(node)
    )


def _fingerprint(source: str, node: ast.AST | None, extra: str = "") -> str:
    text = ast.get_source_segment(source, node) if node is not None else ""
    normalized = " ".join((text or extra).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:10]


def _spawns_server(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "run":
        if isinstance(func.value, ast.Name) and func.value.id == "uvicorn":
            return True
    if isinstance(func, ast.Attribute) and func.attr in {"Popen", "run", "call", "check_call"}:
        args: list[str] = []
        for argument in node.args:
            if isinstance(argument, (ast.List, ast.Tuple)):
                args.extend(
                    elt.value for elt in argument.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                )
        return "uvicorn" in args and "-m" in args
    return False


def _returns_77(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Return) and isinstance(child.value, ast.Constant):
            if child.value.value == 77:
                return True
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Attribute) and func.attr in {"exit", "quit"}:
                if child.args and isinstance(child.args[0], ast.Constant):
                    if child.args[0].value == 77:
                        return True
        if isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call):
            func = child.exc.func
            if isinstance(func, ast.Name) and func.id == "SystemExit":
                if child.exc.args and isinstance(child.exc.args[0], ast.Constant):
                    if child.exc.args[0].value == 77:
                        return True
    return False


def _skip_returns_zero(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int | None:
    """Line of a `[SKIP]` print followed by `return 0` in the same function."""
    prints: list[int] = []
    zero_returns: list[int] = []
    for child in ast.walk(func):
        if isinstance(child, ast.Call):
            func_name = child.func
            if isinstance(func_name, ast.Name) and func_name.id == "print":
                if any(SKIP_PRINT in _literal_prefix(arg) for arg in child.args):
                    prints.append(child.lineno)
        if isinstance(child, ast.Return) and isinstance(child.value, ast.Constant):
            if child.value.value == 0:
                zero_returns.append(child.lineno)
    for line in prints:
        if any(ret > line for ret in zero_returns):
            return line
    return None


def _remote_capable(tree: ast.AST) -> bool:
    for child in ast.walk(tree):
        if isinstance(child, ast.Constant) and child.value == "ETHOS_TEST_BASE":
            return True
        if isinstance(child, ast.ImportFrom) and child.module and "fixture_remote" in child.module:
            return True
    return False


def _http_tmp_path(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in HTTP_METHODS:
        return False
    # Mapping/env lookups such as os.environ.get("X", "/tmp/default") are not
    # HTTP requests; flagging them creates false TP004 findings.
    receiver = func.value
    if isinstance(receiver, ast.Attribute) and receiver.attr in {"environ", "environb"}:
        return False
    if isinstance(receiver, ast.Name) and receiver.id in {"environ", "environb"}:
        return False
    candidates = [*node.args, *(kw.value for kw in node.keywords)]
    for candidate in candidates:
        text = _literal_prefix(candidate)
        if text.lstrip().startswith("/tmp/"):
            return True
    return False


def scan_file(path: Path, root: Path) -> list[Finding]:
    rel = path.relative_to(root).as_posix()
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError) as exc:
        print(f"WARNING: cannot scan {rel}: {exc}", file=sys.stderr)
        return []
    findings: list[Finding] = []
    remote = _remote_capable(tree)
    has_spawn = any(isinstance(node, ast.Call) and _spawns_server(node) for node in ast.walk(tree))
    has_guard = _has_string(tree, "ETHOS_TEST_BASE")
    has_77 = _returns_77(tree)
    # A test that mints its own token and starts its own server is self-contained;
    # only a self-spawn that logs in through PAM depends on the host account.
    pam_login = _has_string(tree, "/api/auth/login") or _has_string(tree, "ETHOS_TEST_USER")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "wait_for_function":
                arg = (
                    node.args[0]
                    if node.args
                    else next(
                        (kw.value for kw in node.keywords if kw.arg in {"expression", "script"}),
                        None,
                    )
                )
                if isinstance(arg, (ast.Constant, ast.JoinedStr)) and _literal_prefix(arg):
                    findings.append(Finding(rel, node.lineno, "TP001", RULES["TP001"], _fingerprint(source, arg)))
            if remote and isinstance(func, ast.Attribute):
                if func.attr == "encode" and isinstance(func.value, ast.Name):
                    if func.value.id == "jwt":
                        findings.append(Finding(rel, node.lineno, "TP003", RULES["TP003"], _fingerprint(source, node)))
            if _http_tmp_path(node):
                findings.append(Finding(rel, node.lineno, "TP004", RULES["TP004"], _fingerprint(source, node)))
            if _spawns_server(node) and pam_login and not (has_guard and has_77):
                findings.append(Finding(rel, node.lineno, "TP002", RULES["TP002"], _fingerprint(source, node)))
        if isinstance(node, ast.Attribute):
            if node.attr == "JWT_SECRET" and isinstance(node.ctx, ast.Load) and remote:
                findings.append(Finding(rel, node.lineno, "TP003", RULES["TP003"], _fingerprint(source, node)))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == "INDEX_DB":
                    findings.append(Finding(rel, node.lineno, "TP005", RULES["TP005"], _fingerprint(source, target)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            line = _skip_returns_zero(node)
            if line is not None:
                findings.append(Finding(rel, line, "TP006", RULES["TP006"], _fingerprint(source, None, node.name)))

    if has_spawn and pam_login and not (has_guard and has_77):
        # The call-site finding already covers this; keep one stable location.
        spawn_lines = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Call) and _spawns_server(node)]
        if spawn_lines:
            findings.append(
                Finding(rel, min(spawn_lines), "TP002", RULES["TP002"], _fingerprint(source, None, "spawn"))
            )

    unique: dict[tuple[int, str], Finding] = {}
    for finding in findings:
        unique.setdefault((finding.line, finding.rule), finding)
    return sorted(unique.values(), key=lambda f: (f.line, f.rule))


def _load_baseline(path: Path) -> set[str]:
    keys: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        keys.add(line)
    return keys


def _write_baseline(path: Path, findings: list[Finding]) -> None:
    lines = [
        "# Known test-portability findings. Review, do not grow blindly.",
        "# Format: tests/<file>.py:RULE:<source fingerprint> (line-number independent).",
        *sorted({finding.key for finding in findings}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "test portability guard").splitlines()[0])
    parser.add_argument("paths", nargs="*", help="test files (default: tests/test_*.py)")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--baseline", type=Path, help="baseline file (default: scripts/…txt)")
    parser.add_argument("--no-baseline", action="store_true", help="ignore the baseline")
    parser.add_argument("--strict", action="store_true", help="exit 1 on every finding")
    parser.add_argument("--update-baseline", action="store_true", help="write the baseline")
    parser.add_argument("--format", choices=("text", "github"), default="text")
    args = parser.parse_args()

    root = args.root.resolve()
    if not (root / "tests").is_dir():
        print(f"FAIL: {root} does not look like the repo root (no tests/)", file=sys.stderr)
        return 2
    default_baseline = root / "scripts" / "test_portability_baseline.txt"
    baseline_path = (args.baseline or default_baseline).resolve()

    if args.paths:
        paths = [(root / p).resolve() if not Path(p).is_absolute() else Path(p) for p in args.paths]
    else:
        paths = sorted((root / "tests").glob("test_*.py"))

    findings: list[Finding] = []
    for path in paths:
        if not path.is_file():
            print(f"FAIL: no such file: {path}", file=sys.stderr)
            return 2
        findings.extend(scan_file(path, root))

    if args.update_baseline:
        _write_baseline(baseline_path, findings)
        print(f"Wrote {baseline_path} ({len(findings)} finding(s))")
        return 0

    baseline: set[str] = set()
    if not args.no_baseline and baseline_path.is_file():
        baseline = _load_baseline(baseline_path)

    new = findings if args.strict else [f for f in findings if f.key not in baseline]
    known = len(findings) - len(new)

    for finding in new:
        message = f"{finding.rule}: {finding.message}"
        if args.format == "github":
            print(f"::error file={finding.path},line={finding.line},title={finding.rule}::{message}")
        else:
            print(f"{finding.path}:{finding.line}: {message}")

    if new:
        print(
            f"\nFAIL: {len(new)} new test-portability finding(s)"
            + (f" ({known} baselined; --strict shows all)" if known else ""),
            file=sys.stderr,
        )
        return 1
    print(f"OK: no new test-portability findings ({len(findings)} total, {known} baselined)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
