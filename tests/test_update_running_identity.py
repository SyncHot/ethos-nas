#!/usr/bin/env python3
"""Regression #112: a checkout pulled ahead of the running process must not hide updates.

`current_release()` must describe the code the process actually loaded, not the
newer git HEAD that may already sit on disk (for example after an operator
pulled the repo without restarting, or after the release-index commit). If it
re-reads git live, a running 2.56.26 process on a checkout at build 593 compares
593 >= the indexed build 590 and reports "up to date" forever.
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import os  # noqa: E402

os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-update-running-"))

from backend.services import update_service  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def fake_git(sha: str, count: int):
    def _git(*args):
        if args[:1] == ("rev-parse",) and "--is-shallow-repository" in args:
            return "false"
        if args[:1] == ("rev-list",):
            return str(count)
        if args[:1] == ("rev-parse",) and "--short" in args:
            return sha
        return ""

    return _git


original_git = update_service._git
original_identity = update_service._RUNNING_GIT
try:
    # Process starts while the checkout is at build 100 / old1111.
    update_service._git = fake_git("old1111", 100)
    update_service._RUNNING_GIT = update_service._read_git_identity()

    # Later the same process keeps running while the checkout advances to 120.
    update_service._git = fake_git("new2222", 120)

    current = update_service.current_release()
    check("running identity keeps startup sha", current["git_sha"] == "old1111", str(current))
    check("running identity keeps startup build", current["build"] == 100, str(current))

    latest = {"version": "9.9.9", "git_sha": "new2222", "build": 110}
    check(
        "newer signed index is still offered when the checkout is ahead",
        update_service.is_newer(latest, current) is True,
        f"{latest} vs {current}",
    )
finally:
    update_service._git = original_git
    update_service._RUNNING_GIT = original_identity

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
