#!/usr/bin/env python3
"""Static guard — detached create_task must go through task_registry.spawn (#117).

The rule (backend/services/task_registry.py module docstring; audit §7.1 STA-1,
docs/audit/ETHOS_NAS_AUDIT.md): fire-and-forget `asyncio.create_task(...)` calls
are invisible to shutdown draining, their exceptions can go unobserved, and the
GC may drop the reference mid-flight. Tasks the caller assigns or awaits may
keep using `create_task`; *bare* expression-statement calls in
backend/routers/** and backend/services/** must be routed through
`task_registry.spawn()` / `spawn_on_loop()` instead.

ALLOWLIST is empty by design — after #117 every bare site is migrated. It may
only grow with a justification reviewed in the same commit.

No server needed.

Run:  .venv/bin/python tests/test_task_detach_guard.py
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_ROOTS = [ROOT / "backend" / "routers", ROOT / "backend" / "services"]

# "relative/path.py::function_name" — entries need an in-commit justification.
ALLOWLIST: set[str] = set()


def _files():
    """Backend sources under the scanned roots — `data/` holds artifacts, not code."""
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            parts = path.relative_to(ROOT).parts[:-1]
            if "data" in parts:
                continue
            yield path


def _is_create_task_call(node: ast.AST) -> bool:
    """True for `<anything>.create_task(...)` — asyncio, a loop var, get_running_loop()."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "create_task"
    )


def _scan(path: Path) -> list[tuple[int, str]]:
    """Return [(lineno, enclosing_function)] for bare create_task expression statements."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: list[tuple[int, str]] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._stack = ["<module>"]

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._stack.append(node.name)
            self.generic_visit(node)
            self._stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._stack.append(node.name)
            self.generic_visit(node)
            self._stack.pop()

        def visit_Expr(self, node: ast.Expr) -> None:
            # A bare call statement is the detached shape; assignments, awaits,
            # gather()/list arguments and returns all keep a reference.
            if _is_create_task_call(node.value):
                violations.append((node.lineno, self._stack[-1]))
            self.generic_visit(node)

    _Visitor().visit(tree)
    return violations


def main() -> int:
    violations: list[str] = []
    scanned = 0
    for path in _files():
        scanned += 1
        rel = path.relative_to(ROOT).as_posix()
        try:
            found = _scan(path)
        except SyntaxError as exc:
            print(f"FAIL — {rel}: syntax error: {exc}")
            return 1
        for lineno, func in found:
            if f"{rel}::{func}" in ALLOWLIST:
                continue
            violations.append(
                f"{rel}:{lineno} in {func}() — bare create_task; "
                "use task_registry.spawn()/spawn_on_loop() (#117)"
            )
    if violations:
        print("FAIL — detached create_task sites:")
        for v in violations:
            print(f"  {v}")
        return 1
    print(f"OK — {scanned} files scanned, 0 bare create_task calls "
          "in backend/routers + backend/services")
    return 0


if __name__ == "__main__":
    sys.exit(main())
