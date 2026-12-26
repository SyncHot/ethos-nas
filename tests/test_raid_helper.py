#!/usr/bin/env python3
"""Guard tests for the root RAID helper `deploy/ethos-raid` (#515).

The helper runs as root through an argument-free sudoers rule, so every
mdadm invocation is mocked here — nothing is created, stopped or inspected.
Static checks cover setup_scripts/setup_service.sh: the helper install block,
the consolidated sudoers rule and the absence of any direct `mdadm` rule.

Run: .venv/bin/python tests/test_raid_helper.py
"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent
# The helper's `subprocess` is this process's global module — keep the real
# one around for the static checks below before any monkeypatching happens.
REAL_SUBPROCESS_RUN = subprocess.run
os.environ.setdefault("ETHOS_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="ethos-raid-helper-")) / "data"))
os.environ.setdefault("ETHOS_JWT_SECRET", "raid-helper-test-secret")
sys.path.insert(0, str(ROOT))

HELPER_PATH = ROOT / "deploy" / "ethos-raid"
SETUP_PATH = ROOT / "setup_scripts" / "setup_service.sh"

loader = importlib.machinery.SourceFileLoader("ethos_raid", str(HELPER_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
if spec is None:
    raise RuntimeError("cannot build helper module spec")
helper = cast(Any, importlib.util.module_from_spec(cast(importlib.machinery.ModuleSpec, spec)))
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


class _FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _fake_run_factory(calls, proc=None):
    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return proc if proc is not None else _FakeProc(stdout="mdadm: ok\n")

    return fake_run


def main() -> int:
    # ── 1. Request validation (pure — no root, no mdadm) ────────────────────
    check("rejects non-dict request", _expect_error(["create"]) is not None)
    check(
        "rejects unknown action",
        _expect_error({"action": "destroy", "md": "/dev/md0"}) is not None,
    )
    check(
        "rejects wrong key set for stop",
        _expect_error({"action": "stop", "md": "/dev/md0", "level": 1}) is not None,
    )
    check(
        "rejects md outside /dev/md0-15",
        all(
            _expect_error({"action": "detail", "md": bad}) is not None
            for bad in ("/dev/sda1", "/etc/passwd", "md0", "/dev/md99", "/dev/md/0")
        ),
    )

    # Block-device + mdstat checks are monkeypatched: tests never need real disks.
    block_devices = {"/dev/md0", "/dev/sdb1", "/dev/sdc1", "/dev/sdb2"}
    helper._is_block_device = lambda path: path in block_devices
    mdstat_file = Path(tempfile.mkdtemp(prefix="ethos-raid-mdstat-")) / "mdstat"
    mdstat_file.write_text(
        "Personalities : [raid1]\nmd1 : active raid1 sdb2[0] sdc2[1]\n"
        "      195310144 blocks super 1.2 [2/2] [UU]\n\nunused devices: <none>\n"
    )
    helper._MDSTAT_PATH = str(mdstat_file)

    check(
        "mdstat parser finds active members",
        helper._active_array_members() == {"sdb2", "sdc2"},
        str(helper._active_array_members()),
    )

    create_req = {"action": "create", "md": "/dev/md0", "level": 1, "disks": ["/dev/sdb1", "/dev/sdc1"]}
    check("create rejects existing array", _expect_error(create_req) is not None)
    check(
        "create rejects RAID5 (product decision out of scope)",
        _expect_error({**create_req, "md": "/dev/md5", "level": 5}) is not None,
    )
    check(
        "create rejects boolean level",
        _expect_error({**create_req, "md": "/dev/md5", "level": True}) is not None,
    )
    check(
        "create rejects single disk",
        _expect_error({**create_req, "md": "/dev/md5", "disks": ["/dev/sdb1"]}) is not None,
    )
    check(
        "create rejects duplicate disks",
        _expect_error({**create_req, "md": "/dev/md5", "disks": ["/dev/sdb1", "/dev/sdb1"]}) is not None,
    )
    check(
        "create rejects non-block-device paths",
        _expect_error({**create_req, "md": "/dev/md5", "disks": ["/tmp/x", "/dev/sdb1"]}) is not None,
    )
    check(
        "create rejects shell-injection-looking paths",
        _expect_error({**create_req, "md": "/dev/md5", "disks": ["/dev/sdb1; rm -rf /", "/dev/sdc1"]}) is not None,
    )
    check(
        "create rejects disks already in an active array",
        _expect_error({**create_req, "md": "/dev/md5", "disks": ["/dev/sdb2", "/dev/sdc1"]}) is not None,
    )
    check("stop/detail reject missing array", _expect_error({"action": "stop", "md": "/dev/md9"}) is not None)

    # ── 2. Execution paths (mdadm fully mocked) ─────────────────────────────
    calls = []
    helper.subprocess.run = _fake_run_factory(calls)
    helper.shutil.which = lambda name: "/usr/sbin/mdadm"

    # /dev/md5 deliberately absent from block_devices: create requires the
    # target array NOT to exist yet.
    resp = helper.handle_request({**create_req, "md": "/dev/md5"})
    check("create returns ok", resp.get("ok") is True and resp["md"] == "/dev/md5")
    args, kwargs = calls[-1]
    check(
        "create passes a validated argument list to mdadm",
        args
        == [
            "mdadm",
            "--create",
            "/dev/md5",
            "--level=1",
            "--raid-devices=2",
            "/dev/sdb1",
            "/dev/sdc1",
            "--run",
        ],
        str(args),
    )
    check("create never uses shell=True", not kwargs.get("shell", False))

    resp = helper.handle_request({"action": "stop", "md": "/dev/md0"})
    args, kwargs = calls[-1]
    check("stop returns ok", resp.get("ok") is True)
    check("stop argv is exact", args == ["mdadm", "--stop", "/dev/md0"], str(args))

    resp = helper.handle_request({"action": "detail", "md": "/dev/md0"})
    args, _ = calls[-1]
    check("detail returns mdadm output", resp.get("ok") is True and "mdadm: ok" in resp["detail"])
    check("detail argv is exact", args == ["mdadm", "--detail", "/dev/md0"], str(args))

    # mdadm failure → HelperError + journal log.
    helper.subprocess.run = _fake_run_factory([], proc=_FakeProc(returncode=1, stderr="mdadm: fail\n"))
    logged = []
    helper.syslog.syslog = lambda prio, msg: logged.append(msg)
    err = _expect_error({"action": "stop", "md": "/dev/md0"})
    check("mdadm failure raises HelperError", err is not None and err.code == 4)
    check("mdadm failure is logged to syslog", any("mdadm failed" in m for m in logged))

    # mdadm missing → clean error, no subprocess.
    helper.shutil.which = lambda name: None
    calls.clear()
    err = _expect_error({"action": "detail", "md": "/dev/md0"})
    check("missing mdadm raises HelperError", err is not None and not calls)

    # ── 3. main() contract (non-root refusal, stdin-only) ───────────────────
    helper.os.geteuid = lambda: 1000
    check("main refuses non-root", helper.main() == 1)
    helper.os.geteuid = lambda: 0
    sys.argv = ["ethos-raid", "extra"]
    check("main rejects argv arguments", helper.main() == 1)
    sys.argv = ["ethos-raid"]

    # ── 4. setup_service.sh wiring (static) ─────────────────────────────────
    setup_src = SETUP_PATH.read_text(encoding="utf-8")
    check(
        "helper bin path declared",
        'RAID_HELPER_BIN="/usr/local/bin/ethos-raid"' in setup_src,
    )
    check(
        "argument-free sudoers rule present",
        '"${TARGET_USER} ALL=(root) NOPASSWD: ${RAID_HELPER_BIN}"' in setup_src,
    )
    mdadm_rules = [
        line
        for line in setup_src.splitlines()
        if "NOPASSWD" in line and "mdadm" in line.lower() and not line.strip().startswith("#")
    ]
    check("no direct mdadm sudoers rule", not mdadm_rules, str(mdadm_rules))
    check(
        "helper installed by setup_service.sh",
        'install -m 0755 -o root -g root "${RAID_SRC}" "${RAID_HELPER_BIN}"' in setup_src,
    )
    check("uninstall removes the helper", 'rm -f "${RAID_HELPER_BIN}"' in setup_src)

    # bash syntax of the installer must stay valid (real subprocess.run).
    proc = REAL_SUBPROCESS_RUN(["bash", "-n", str(SETUP_PATH)], capture_output=True, text=True)
    check("setup_service.sh passes bash -n", proc.returncode == 0, proc.stderr[:200])

    # visudo syntax check of the generated rule shape (best effort — visudo may
    # be absent on a dev host; the installer itself validates before install).
    if shutil.which("visudo"):
        with tempfile.NamedTemporaryFile("w", suffix=".sudoers", delete=False) as fh:
            fh.write("ethos-nas ALL=(root) NOPASSWD: /usr/local/bin/ethos-raid\n")
            tmp = fh.name
        try:
            proc = REAL_SUBPROCESS_RUN(["visudo", "-cf", tmp], capture_output=True, text=True)
            check("sudoers rule passes visudo -cf", proc.returncode == 0, proc.stderr[:200])
        finally:
            os.unlink(tmp)
    else:
        print("  [SKIP] visudo not available on this host")

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
