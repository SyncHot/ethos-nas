#!/usr/bin/env python3
"""Guard: requirements.lock stays in sync with requirements.txt (#457).

The update paths (``deploy/ethos-update``, ``setup_scripts/install.sh``) install
from the pinned ``requirements.lock`` so server updates are reproducible. When
``requirements.txt`` changes without regenerating the lock, servers would drift
apart again — this check fails CI on exactly that drift:

* every direct requirement of ``requirements.txt`` must be pinned in the lock;
* the pinned version must satisfy every specifier from ``requirements.txt``.

Regenerate after changing requirements.txt (header of requirements.lock):

    python3 -m venv /tmp/lock-venv
    /tmp/lock-venv/bin/pip install -r requirements.txt
    /tmp/lock-venv/bin/pip freeze | sort -f   # -> requirements.lock

Standalone script (no pytest needed), run via ``scripts/ci_fast.sh``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
LOCK = ROOT / "requirements.lock"

# name[extras] followed by an optional comma-separated specifier list.
REQ_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*(?P<spec>.*)$")
LOCK_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)==(?P<version>[^#\s]+)")


def _norm(name: str) -> str:
    """PEP 503 normalisation (PyYAML == pyyaml, python-multipart == ...)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = REQ_RE.match(line)
        if not m:
            raise SystemExit(f"{path.name}: cannot parse requirement line: {line!r}")
        out.append((_norm(m.group("name")), m.group("spec").strip()))
    return out


def parse_lock(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(
            f"{path} missing — regenerate it from requirements.txt "
            "(see the regeneration recipe in tests/test_requirements_lock.py)"
        )
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = LOCK_RE.match(line)
        if not m:
            raise SystemExit(f"{path.name}: expected 'name==version' lines, got {line!r}")
        out[_norm(m.group("name"))] = m.group("version")
    return out


def main() -> int:
    failures: list[str] = []

    reqs = parse_requirements(REQUIREMENTS)
    lock = parse_lock(LOCK)

    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError:  # pragma: no cover — dev deps always provide it
        print("ERROR: 'packaging' is required (pip install -r requirements-dev.txt)")
        return 1

    for name, spec in reqs:
        if name not in lock:
            failures.append(f"{name}: pinned in requirements.txt but missing from requirements.lock")
            continue
        version = lock[name]
        if not spec:
            continue
        try:
            ok = SpecifierSet(spec).contains(Version(version))
        except InvalidVersion:
            failures.append(f"{name}: lock version {version!r} is not a valid version")
            continue
        if not ok:
            failures.append(
                f"{name}{spec}: requirements.lock pins {version}, which does not satisfy "
                f"requirements.txt — regenerate the lock"
            )

    # Sanity: the lock must pin every package exactly once (no duplicates, no
    # range specifiers that would defeat reproducibility).
    seen: set[str] = set()
    for line in LOCK.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = LOCK_RE.match(line)
        if m:
            norm = _norm(m.group("name"))
            if norm in seen:
                failures.append(f"duplicate pin in requirements.lock: {m.group('name')}")
            seen.add(norm)

    if failures:
        print(f"\n{len(failures)} check(s) failed:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(
        f"requirements.lock OK — {len(reqs)} direct requirements pinned, "
        f"{len(lock)} packages total"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
