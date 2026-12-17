#!/usr/bin/env python3
"""Unit + static tests for the root process-signal helper (#138).

`deploy/ethos-process-kill` runs as root through sudo, so every signal is
mocked here. The backend fallback (`_run_kill_helper`) is exercised with a fake
`subprocess.run`; nothing is killed.

Run: .venv/bin/python tests/test_process_kill_helper.py
"""

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("ETHOS_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="ethos-pk-")) / "data"))
os.environ.setdefault("ETHOS_JWT_SECRET", "pk-test-secret")
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from backend.routers import processes as proc_router  # noqa: E402

HELPER_PATH = ROOT / "deploy" / "ethos-process-kill"
SETUP_PATH = ROOT / "setup_scripts" / "setup_service.sh"
MANIFEST_PATH = ROOT / "deploy" / "provision.json"

loader = importlib.machinery.SourceFileLoader("ethos_process_kill", str(HELPER_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
if spec is None:
    raise RuntimeError("cannot build helper module spec")
helper = importlib.util.module_from_spec(cast(importlib.machinery.ModuleSpec, spec))
sys.modules[loader.name] = helper
loader.exec_module(helper)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _expect_error(request):
    try:
        helper.handle_request(request)
    except helper.HelperError as exc:
        return exc
    return None


def _fake_result(returncode=0, stdout="", stderr=""):
    return type("Result", (), {"returncode": returncode, "stdout": stdout, "stderr": stderr})()


def main() -> int:
    calls = []

    def fake_kill(pid, sig):
        calls.append((pid, sig))

    helper.os.kill = fake_kill
    helper.os.getpid = lambda: 4242

    response = helper.handle_request({"pid": 1234, "signal": "TERM"})
    check(
        "TERM request sends SIGTERM",
        response == {"ok": True, "pid": 1234, "signal": "TERM"} and calls == [(1234, signal.SIGTERM)],
    )
    response = helper.handle_request({"pid": 1234, "signal": "KILL"})
    check(
        "KILL request sends SIGKILL",
        response == {"ok": True, "pid": 1234, "signal": "KILL"} and calls[-1] == (1234, signal.SIGKILL),
    )

    before = len(calls)
    for name, request in (
        ("PID 1", {"pid": 1, "signal": "TERM"}),
        ("PID 0", {"pid": 0, "signal": "TERM"}),
        ("negative PID", {"pid": -5, "signal": "TERM"}),
        ("bool PID", {"pid": True, "signal": "TERM"}),
        ("string PID", {"pid": "123", "signal": "TERM"}),
        ("float PID", {"pid": 12.0, "signal": "TERM"}),
        ("PID above max", {"pid": 4194305, "signal": "TERM"}),
        ("helper's own PID", {"pid": 4242, "signal": "TERM"}),
        ("unknown signal", {"pid": 1234, "signal": "HUP"}),
        ("lowercase signal", {"pid": 1234, "signal": "term"}),
        ("null signal", {"pid": 1234, "signal": None}),
        ("extra keys", {"pid": 1234, "signal": "TERM", "cmd": "id"}),
        ("missing signal", {"pid": 1234}),
        ("non-object request", [1234, "TERM"]),
    ):
        err = _expect_error(request)
        check(f"rejects {name}", err is not None and err.code == 5)
    check("rejected requests send no signal", len(calls) == before)

    for exc, expected_code, label in (
        (ProcessLookupError(), 3, "missing process → exit 3"),
        (PermissionError(), 4, "permission denied → exit 4"),
        (OSError("boom"), 5, "generic OS error → exit 5"),
    ):
        helper.os.kill = lambda pid, sig, exc=exc: (_ for _ in ()).throw(exc)
        err = _expect_error({"pid": 1234, "signal": "TERM"})
        check(label, err is not None and err.code == expected_code, f"{err!r} code={getattr(err, 'code', None)}")

    helper_text = HELPER_PATH.read_text(encoding="utf-8")
    check("helper requires root", "os.geteuid() != 0" in helper_text)
    check("helper is executable", os.access(HELPER_PATH, os.X_OK))
    check("helper rejects command-line arguments", "len(sys.argv) != 1" in helper_text)
    check("helper reads a bounded stdin request", "sys.stdin.buffer.read(_MAX_REQUEST_BYTES + 1)" in helper_text)
    check("helper allows only TERM and KILL", '{"TERM": signal.SIGTERM, "KILL": signal.SIGKILL}' in helper_text)
    check("helper uses no subprocess/shell", "subprocess" not in helper_text and "shell=True" not in helper_text)

    setup = SETUP_PATH.read_text(encoding="utf-8")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    check("setup declares the helper path", 'PROCESS_KILL_HELPER_BIN="/usr/local/bin/ethos-process-kill"' in setup)
    check(
        "setup installs the helper root-owned",
        'install -m 0755 -o root -g root "${PROCESS_KILL_SRC}" "${PROCESS_KILL_HELPER_BIN}"' in setup,
    )
    check("setup removes the helper on uninstall", 'rm -f "${PROCESS_KILL_HELPER_BIN}"' in setup)
    check(
        "sudoers grants only the argument-free helper",
        'NOPASSWD: ${PROCESS_KILL_HELPER_BIN}"' in setup and "NOPASSWD: ${PROCESS_KILL_HELPER_BIN} *" not in setup,
    )
    names = {item.get("name") for item in manifest.get("helpers") or []}
    check("provision manifest ships the helper", "ethos-process-kill" in names)
    check(
        "provision manifest rule is argument-free",
        "ethos-nas ALL=(root) NOPASSWD: /usr/local/bin/ethos-process-kill" in (manifest.get("sudoers") or []),
    )

    sub_calls = []

    def fake_run(args, **kwargs):
        sub_calls.append((args, kwargs))
        return _fake_result(0)

    real_run = proc_router.subprocess.run
    real_process = proc_router.psutil.Process
    proc_router.subprocess.run = fake_run
    try:
        res = proc_router._run_kill_helper(77, "TERM")
        args, kwargs = sub_calls[-1]
        check(
            "helper invoked via sudo -n, no shell",
            args == ["sudo", "-n", "/usr/local/bin/ethos-process-kill"] and "shell" not in kwargs,
        )
        check("helper receives a JSON stdin request", json.loads(kwargs["input"]) == {"pid": 77, "signal": "TERM"})
        check("helper success returns ok", res["ok"] and res["signal"] == "TERM" and "SIGTERM" in res["message"])

        proc_router.subprocess.run = lambda *a, **k: _fake_result(3)
        try:
            proc_router._run_kill_helper(77, "KILL")
            code = 0
        except HTTPException as exc:
            code = exc.status_code
        check("missing process maps to 404", code == 404, str(code))

        proc_router.subprocess.run = lambda *a, **k: _fake_result(4)
        try:
            proc_router._run_kill_helper(77, "KILL")
            code = 0
        except HTTPException as exc:
            code = exc.status_code
        check("permission denied maps to 403", code == 403, str(code))

        proc_router.subprocess.run = lambda *a, **k: _fake_result(5, stderr="Cannot terminate system process")
        try:
            proc_router._run_kill_helper(77, "TERM")
            code = 0
        except HTTPException as exc:
            code = exc.status_code
        check("helper refusal maps to 400", code == 400, str(code))

        proc_router.subprocess.run = lambda *a, **k: _fake_result(1, stderr="sudo: a password is required")
        try:
            proc_router._run_kill_helper(77, "TERM")
            code = 0
        except HTTPException as exc:
            code = exc.status_code
        check("sudo/install failure keeps 403", code == 403, str(code))

        def _timeout(*_a, **_k):
            raise proc_router.subprocess.TimeoutExpired(cmd="helper", timeout=1)

        proc_router.subprocess.run = _timeout
        try:
            proc_router._run_kill_helper(77, "TERM")
            code = 0
        except HTTPException as exc:
            code = exc.status_code
        check("helper timeout maps to 504", code == 504, str(code))

        class DeniedProcess:
            def __init__(self, pid):
                raise proc_router.psutil.AccessDenied(pid)

        proc_router.psutil.Process = DeniedProcess
        proc_router.subprocess.run = fake_run
        response = asyncio.run(proc_router.kill_process(77, "TERM"))
        check(
            "AccessDenied falls back to the helper",
            response["ok"] and sub_calls[-1][0] == ["sudo", "-n", "/usr/local/bin/ethos-process-kill"],
        )
    finally:
        proc_router.subprocess.run = real_run
        proc_router.psutil.Process = real_process

    router_text = (ROOT / "backend" / "routers" / "processes.py").read_text(encoding="utf-8")
    check("fallback runs off the event loop", "asyncio.to_thread(_run_kill_helper, pid, sig)" in router_text)
    check("backend never uses shell=True", "shell=True" not in router_text)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
