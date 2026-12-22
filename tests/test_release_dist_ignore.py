#!/usr/bin/env python3
"""Guard for #336 — release tarballs must never re-enter git.

Incident 2026-12-22: `releases/dist/v2.57.71.tar.gz` / `v2.57.72.tar.gz`
(>100 MiB) were committed via a broad `git add releases`, and the GitHub
mirror now rejects every push containing them (GH001).

Checks:
  1. `.gitignore` blocks `releases/dist/**` (git check-ignore in this repo)
  2. no file under `releases/dist/` is tracked (`git ls-files`)
  3. `scripts/ethos-release` no longer suggests a broad `git add releases`

Run:
    .venv/bin/python tests/test_release_dist_ignore.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return ok


def main() -> int:
    # 1. .gitignore blocks the dist tarballs
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "releases/dist/v9.9.9.tar.gz"],
        cwd=ROOT,
    )
    check("git check-ignore releases/dist/v9.9.9.tar.gz", ignored.returncode == 0, f"exit={ignored.returncode}")

    # 2. nothing under releases/dist is tracked
    ls = subprocess.run(["git", "ls-files", "releases/dist"], cwd=ROOT, capture_output=True, text=True)
    tracked = [line for line in ls.stdout.splitlines() if line.strip()]
    check("no releases/dist file tracked", not tracked, f"tracked={tracked}")

    # 3. the publish hint must not sweep dist/ into history
    src = (ROOT / "scripts" / "ethos-release").read_text(encoding="utf-8")
    check("publish hint avoids broad 'git add releases'", "git add releases &&" not in src)
    check("publish hint names the signed index files", "index.json.sig" in src)

    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    print("ALL PASS — release dist artifacts stay out of git (#336)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
