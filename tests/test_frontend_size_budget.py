#!/usr/bin/env python3
"""Static guard — per-module size budget for frontend modules (audit A5, #290).

The rule (docs/audit/OPTIMIZATION_ROADMAP.md → P3 items, audit finding A5):
frontend modules under `frontend/static/**` may not grow unbounded. Every
`.js`/`.css` module has a byte budget; the guard fails when a module exceeds
it, so growth becomes a conscious decision (split the module, or raise its
budget here with a comment).

Budgets live in ONE place: `BUDGETS` below (repo-relative path → max bytes)
plus `DEFAULT_BUDGET` for every other module. Rationale:

- Each explicit budget is the module's size at landing time + ~20 % headroom,
  rounded up to 500 B. Headroom keeps ordinary edits green; only real growth
  trips the guard.
- `DEFAULT_BUDGET` (56 KB) covers every module not listed above with ≥ ~18 %
  headroom over its current size (2026-12-21 measurement). A module that grows
  past it must get an explicit `BUDGETS` entry — that is the point of the
  guard: no silent unbounded growth.
- `frontend/static/vendor/**` is exempt: third-party minified bundles
  (pdf.js, hls.js, xterm, …) are not our modules and cannot be shrunk.
- Stale entries fail too: a `BUDGETS` key whose file no longer exists means
  the budget was never cleaned up after a rename/removal.

The guard proves itself both ways (acceptance criterion of #290): it fails on
an oversized fixture module in a temp tree and passes on the current tree.

No server needed.

Run:  .venv/bin/python tests/test_frontend_size_budget.py
      .venv/bin/python run_tests.py --filter frontend_size
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_REL = "frontend/static"

EXTENSIONS = {".js", ".css"}

# Modules above DEFAULT_BUDGET at landing time (2026-12-21), each budget =
# size + ~20 % headroom rounded up to 500 B. Raise deliberately, never silently.
BUDGETS: dict[str, int] = {
    "frontend/static/apps/settings.js": 216_000,  # was 179 985 B
    "frontend/static/videos/videos.js": 125_500,  # was 104 341 B
    "frontend/static/apps/packages.js": 113_000,  # was 77 671 B; +Browser apps tab (#605)
    "frontend/static/apps/storage.js": 135_000,  # was ≈47 KB at default-budget landing; +point-in-time snapshots (80d4f68); raised 2026-12-30
    "frontend/static/apps/network.js": 105_000,  # was 63 711 B; raised 2026-12-30; QoS UI added 2027-01-01; Top talkers panel added 2027-01-01 (#958); sections rail split #951 (2027-01-02)
    "frontend/static/terminal/terminal.js": 71_000,  # +key bar trilogy: repeat/steering/customize (#594–#597)
    "frontend/static/css/desktop.css": 85_000,  # was 70 743 B
    "frontend/static/music/offline.js": 83_000,  # was 68 833 B
    "frontend/static/apps/access-control.js": 105_000,  # was 67 119 B; +Account section (#628)
    "frontend/static/books/books.js": 67_500,  # was 56 002 B
    "frontend/static/core/window-manager.js": 65_000,  # was 53 894 B
    "frontend/static/videos/offline.js": 64_000,  # was 53 153 B
    "frontend/static/apps/files.js": 62_500,  # was 51 861 B
    "frontend/static/css/files.css": 60_000,  # was 49 613 B
}

# Every module without an explicit entry gets this budget (≥ ~18 % headroom
# over the largest unlisted module, storage.js ≈ 47 KB, at landing time).
DEFAULT_BUDGET = 56_000


def scan(root: Path) -> list[tuple[str, int, int]]:
    """Return [(relpath, size, budget)] for modules over their budget."""
    static = root / STATIC_REL
    violations: list[tuple[str, int, int]] = []
    if not static.is_dir():
        return violations
    for path in sorted(static.rglob("*")):
        if not path.is_file() or path.suffix not in EXTENSIONS:
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(f"{STATIC_REL}/vendor/"):
            continue  # third-party bundles — exempt (documented above)
        budget = BUDGETS.get(rel, DEFAULT_BUDGET)
        size = path.stat().st_size
        if size > budget:
            violations.append((rel, size, budget))
    return violations


def main() -> int:
    failures = 0

    # 1. Current tree must be green (budgets set with documented headroom).
    violations = scan(ROOT)
    scanned = sum(
        1
        for p in (ROOT / STATIC_REL).rglob("*")
        if p.is_file() and p.suffix in EXTENSIONS and not str(p.relative_to(ROOT)).startswith(f"{STATIC_REL}/vendor/")
    )
    for rel, size, budget in violations:
        print(f"FAIL {rel}: {size} B > budget {budget} B — split the module or raise its budget deliberately")
        failures += 1
    if not violations:
        print(f"OK   current tree green: {scanned} modules within budget")

    # 2. No stale budget entries (file renamed/removed without cleanup).
    for rel in sorted(BUDGETS):
        if not (ROOT / rel).is_file():
            print(f"FAIL stale budget entry: {rel} no longer exists — remove it from BUDGETS")
            failures += 1

    # 3. Fixture proof — the guard fails on an oversized module, passes a small
    #    one, and exempts vendor bundles (acceptance criterion of #290).
    with tempfile.TemporaryDirectory(prefix="ethos-size-budget-") as td:
        tmp = Path(td)
        (tmp / STATIC_REL / "apps").mkdir(parents=True)
        (tmp / STATIC_REL / "vendor").mkdir()
        over = BUDGETS["frontend/static/apps/settings.js"] + 1
        (tmp / "frontend/static/apps/settings.js").write_bytes(b"x" * over)
        (tmp / "frontend/static/apps/small.js").write_bytes(b"x" * 1024)
        (tmp / "frontend/static/vendor/huge.min.js").write_bytes(b"x" * 5_000_000)
        fixture_violations = scan(tmp)
        expected = [("frontend/static/apps/settings.js", over, BUDGETS["frontend/static/apps/settings.js"])]
        if fixture_violations != expected:
            print(f"FAIL fixture proof: expected exactly {expected}, got {fixture_violations}")
            failures += 1
        else:
            print("OK   fixture proof: oversized module flagged, small module and vendor exempt")

    print()
    if failures:
        print(f"{failures} frontend size-budget check(s) failed")
        return 1
    print("All frontend size-budget checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
