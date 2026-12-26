#!/usr/bin/env python3
"""Tests — Editor SSH port forwards (#529).

Unit tests for the forward manager: validation, CRUD, reap, spawn/stop.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-edssh-fwd-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(_DATA_DIR)

from backend.services import editor_ssh_forwards as fwd
from backend.services import editor_ssh_service as svc

_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def unit_tests():
    print("Part A — forward manager unit tests")

    # validation
    try:
        fwd.create_forward("h1", 0, 80)
        check("reject local_port 0", False, "no error")
    except ValueError:
        check("reject local_port 0", True)

    try:
        fwd.create_forward("h1", 8080, 70000)
        check("reject remote_port too big", False, "no error")
    except ValueError:
        check("reject remote_port too big", True)

    # CRUD
    rec = fwd.create_forward("h1", 8080, 80)
    check("create forward returns id", bool(rec.get("id")) and rec["host_id"] == "h1")

    lst = fwd.list_forwards("h1")
    check("list forwards returns created", any(f["id"] == rec["id"] for f in lst))

    # duplicate
    try:
        fwd.create_forward("h1", 8080, 81)
        check("duplicate local_port rejected", False)
    except ValueError:
        check("duplicate local_port rejected", True)

    # reap stale PID
    import subprocess

    proc = subprocess.Popen(["sleep", "0.01"])
    pid = proc.pid
    fwd2 = fwd.create_forward("h1", 9090, 81)
    # manually inject pid
    data = fwd._STORE.load()
    for f in data["forwards"]:
        if f["id"] == fwd2["id"]:
            f["pid"] = pid
            f["status"] = "running"
    fwd._STORE.save(data)

    # wait for process to die
    proc.wait()
    # reap should remove it
    fwd._reap_stale()
    lst2 = fwd.list_forwards("h1")
    check("reap removes dead pid", not any(f["id"] == fwd2["id"] for f in lst2))

    # delete_host_forwards
    fwd.create_forward("h2", 8081, 81)
    fwd.delete_host_forwards("h2")
    check("delete_host_forwards removes entries", len(fwd.list_forwards("h2")) == 0)


def main():
    try:
        unit_tests()
    finally:
        shutil.rmtree(_DATA_DIR, ignore_errors=True)
    failed = [n for n, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
