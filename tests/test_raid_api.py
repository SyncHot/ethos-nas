#!/usr/bin/env python3
"""RAID1 lifecycle API (issue #516) — helper invocation, endpoints, degradation.

Unit-tests the pure parsers and the helper invocation contract (argument-list
subprocess, JSON on stdin, no shell), then exercises the admin endpoints
through a throwaway app instance. Never touches root, mdadm or /proc.

Run:  .venv/bin/python tests/test_raid_api.py
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-raid-api-data-"))
SECRET = "raid-api-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
sys.path.insert(0, str(ROOT))

from backend.services import raid_service  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


CLEAN_DETAIL = """\
/dev/md0:
           Version : 1.2
     Creation Time : Sat Dec 26 01:00:00 2026
        Raid Level : raid1
        Array Size : 1953101248 (1.82 GiB)
     Used Dev Size : 1953102080
      Raid Devices : 2
     Total Devices : 2
       Persistence : Superblock is persistent

             State : clean
    Active Devices : 2
   Working Devices : 2
    Failed Devices : 0
     Spare Devices : 0

Consistency Policy : bitmap

              Number   Major   Minor   RaidDevice State
                 0       8       2        0      active sync   /dev/sda2
                 1       8      18        1      active sync   /dev/sdb2
"""

DEGRADED_DETAIL = """\
/dev/md0:
           Version : 1.2
        Raid Level : raid1
             State : degraded

              Number   Major   Minor   RaidDevice State
                 0       8       2        0      active sync   /dev/sda2
                 1       8      18        1      faulty removed
                 2       8      34               spare disk  /dev/sdc1
"""

DEGRADED_MDSTAT = """Personalities : [raid1]
md0 : active raid1 sda2[0] sdb2[1](F)
      195310144 blocks super 1.2 [2/2] [U_]

unused devices: <none>
"""


def _token(role: str) -> str:
    def enc(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = enc(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = enc(
        json.dumps(
            {
                "sub": "raidtest",
                "username": "raidtest",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = enc(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def main() -> int:
    try:
        print("raid_service — normalize_md")
        check("md0 normalizes", raid_service.normalize_md("md0") == "/dev/md0")
        check("/dev/md12 passes", raid_service.normalize_md("/dev/md12") == "/dev/md12")
        for bad in ("", "md99", "/dev/sda1", "md; rm -rf /", "/dev/md0/.."):
            try:
                raid_service.normalize_md(bad)
                check(f"rejects {bad!r}", False, "no ValueError")
            except ValueError:
                check(f"rejects {bad!r}", True)

        print("raid_service — parse_mdadm_detail")
        clean = raid_service.parse_mdadm_detail(CLEAN_DETAIL)
        check("clean state", clean["state"] == "clean", clean["state"])
        check("level parsed", clean["level"] == "raid1")
        check("two members", len(clean["members"]) == 2, str(clean["members"]))
        check("member healthy", all(m["healthy"] for m in clean["members"]))
        check("member device", clean["members"][0]["device"] == "/dev/sda2")

        degraded = raid_service.parse_mdadm_detail(DEGRADED_DETAIL)
        check("degraded state", degraded["state"] == "degraded")
        states = [m["state"] for m in degraded["members"]]
        check("faulty member detected", any("faulty" in s for s in states), str(states))
        faulty = [m for m in degraded["members"] if not m["healthy"]]
        # Both the faulty member and the spare are non-active; only the
        # active-sync member counts as healthy.
        check(
            "faulty marked unhealthy, active stays healthy",
            len(faulty) == 2
            and any(m["state"] == "faulty removed" for m in faulty)
            and all(m["healthy"] for m in degraded["members"] if m["state"].startswith("active")),
            str(faulty),
        )
        check("empty detail safe", raid_service.parse_mdadm_detail("") == {"state": "", "level": "", "members": []})

        print("raid_service — helper invocation contract")
        captured: dict = {}

        class FakeProc:
            returncode = 0
            stdout = json.dumps({"ok": True, "md": "/dev/md0", "detail": CLEAN_DETAIL})
            stderr = ""

        def fake_run(cmd, input=None, capture_output=None, text=None, timeout=None):
            # No **kwargs on purpose: a shell=True call would raise TypeError here.
            captured["cmd"] = cmd
            captured["input"] = input
            return FakeProc()

        import subprocess as _sp

        real_run = _sp.run
        raid_service.subprocess.run = fake_run  # type: ignore[assignment]
        try:
            result = raid_service.create_raid1("md0", ["/dev/sdb2", "/dev/sdc2"])
            check("create returns helper result", result.get("ok") is True)
            cmd = captured["cmd"]
            check(
                "argument list, no shell string",
                isinstance(cmd, list) and all(isinstance(c, str) for c in cmd),
                str(cmd),
            )
            joined = " ".join(cmd)
            check("sudo -n prefix when non-root", os.geteuid() == 0 or joined.startswith("sudo -n "), joined)
            check("helper path invoked", str(raid_service.RAID_HELPER_PATH) in joined, joined)
            request = json.loads(captured["input"])
            check(
                "JSON request on stdin",
                request == {"action": "create", "md": "/dev/md0", "level": 1, "disks": ["/dev/sdb2", "/dev/sdc2"]},
                str(request),
            )

            class FailProc:
                returncode = 3
                stdout = ""
                stderr = "array does not exist: /dev/md9"

            raid_service.subprocess.run = lambda *a, **k: FailProc()  # type: ignore[assignment]
            try:
                raid_service.stop_array("md9")
                check("helper failure raises", False)
            except raid_service.RaidHelperError as exc:
                check("helper failure raises with code", exc.code == 3, str(exc))

            # Validation happens before any subprocess call.
            calls = {"n": 0}

            def counting_run(*a, **k):
                calls["n"] += 1
                return FakeProc()

            raid_service.subprocess.run = counting_run  # type: ignore[assignment]
            for bad_md, bad_disks in (
                ("md99", ["/dev/sdb2", "/dev/sdc2"]),
                ("md0", ["/etc/passwd", "/dev/sdc2"]),
                ("md0", ["/dev/sdb2"]),
            ):
                try:
                    raid_service.create_raid1(bad_md, bad_disks)
                    check(f"pre-validates {bad_md} {bad_disks}", False)
                except ValueError:
                    check(f"pre-validates {bad_md} {bad_disks}", True)
            check("no subprocess call on invalid input", calls["n"] == 0, str(calls))
        finally:
            raid_service.subprocess.run = real_run  # type: ignore[assignment]

        print("raid_service — degradation notification")
        emitted: list[dict] = []
        import backend.services.notifications_service as notifications_service

        real_emit = notifications_service.emit_event
        notifications_service.emit_event = lambda kind, title, message="", **kw: emitted.append(  # type: ignore[assignment]
            {"kind": kind, "title": title, "message": message, **kw}
        )
        try:
            with tempfile.TemporaryDirectory(prefix="ethos-raid-mdstat-") as tmp:
                fake = Path(tmp) / "mdstat"
                fake.write_text(DEGRADED_MDSTAT, encoding="utf-8")
                names = raid_service.check_degradation(mdstat_path=fake)
            check("degraded array detected", names == ["md0"], str(names))
            check("one event per degraded array", len(emitted) == 1, str(emitted))
            if emitted:
                check("warning kind", emitted[0]["kind"] == "warning")
                check("dedupe_key per array", emitted[0].get("dedupe_key") == "raid-degraded:md0", str(emitted[0]))
                check("member flagged in message", "sdb2(faulty)" in emitted[0]["message"], emitted[0]["message"])
            # Healthy mdstat emits nothing.
            emitted.clear()
            with tempfile.TemporaryDirectory(prefix="ethos-raid-mdstat-") as tmp:
                fake = Path(tmp) / "mdstat"
                fake.write_text(
                    "md0 : active raid1 sda2[0] sdb2[1]\n      195310144 blocks super 1.2 [2/2] [UU]\n",
                    encoding="utf-8",
                )
                check("healthy → no events", raid_service.check_degradation(mdstat_path=fake) == [])
            check("healthy mdstat emits nothing", len(emitted) == 0, str(emitted))
        finally:
            notifications_service.emit_event = real_emit  # type: ignore[assignment]

        print("storage router — RAID endpoints")
        from fastapi.testclient import TestClient  # noqa: E402
        from backend.main import app  # noqa: E402

        client = TestClient(app)
        admin = {"Authorization": f"Bearer {_token('admin')}"}
        user = {"Authorization": f"Bearer {_token('user')}"}

        check(
            "anonymous create rejected",
            client.post("/api/storage/raid", json={"md": "md0", "disks": ["a", "b"]}).status_code == 401,
        )
        resp = client.post("/api/storage/raid", json={"md": "md0", "disks": ["/dev/sdb2", "/dev/sdc2"]}, headers=user)
        check("non-admin create is 403", resp.status_code == 403, str(resp.status_code))
        resp = client.get("/api/storage/raid/md0", headers=user)
        check("non-admin detail is 403", resp.status_code == 403, str(resp.status_code))

        # Admin paths with the helper mocked at the service boundary.
        calls_seen: list[dict] = []

        def fake_create(md, disks):
            calls_seen.append({"action": "create", "md": md, "disks": disks})
            return {"ok": True, "md": raid_service.normalize_md(md)}

        def fake_stop(md):
            calls_seen.append({"action": "stop", "md": md})
            return {"ok": True, "md": raid_service.normalize_md(md)}

        def fake_detail(md):
            calls_seen.append({"action": "detail", "md": md})
            return {"md": raid_service.normalize_md(md), **raid_service.parse_mdadm_detail(DEGRADED_DETAIL)}

        real_create, real_stop, real_detail = (
            raid_service.create_raid1,
            raid_service.stop_array,
            raid_service.array_detail,
        )
        raid_service.create_raid1 = fake_create  # type: ignore[assignment]
        raid_service.stop_array = fake_stop  # type: ignore[assignment]
        raid_service.array_detail = fake_detail  # type: ignore[assignment]
        try:
            resp = client.post(
                "/api/storage/raid", json={"md": "md0", "disks": ["/dev/sdb2", "/dev/sdc2"]}, headers=admin
            )
            check("admin create 200", resp.status_code == 200, resp.text[:200])
            body = resp.json() if resp.status_code == 200 else {}
            check("create response ok+md", body.get("ok") is True and body.get("md") == "/dev/md0", str(body))

            resp = client.post("/api/storage/raid/stop", json={"md": "md0"}, headers=admin)
            check("admin stop 200", resp.status_code == 200, resp.text[:200])

            resp = client.get("/api/storage/raid/md0", headers=admin)
            check("admin detail 200", resp.status_code == 200, resp.text[:200])
            body = resp.json() if resp.status_code == 200 else {}
            check(
                "detail has per-member health",
                len(body.get("members", [])) == 3 and body.get("state") == "degraded",
                str(body),
            )

            resp = client.post(
                "/api/storage/raid", json={"md": "md99", "disks": ["/dev/sdb2", "/dev/sdc2"]}, headers=admin
            )
            check("invalid md → 422", resp.status_code == 422, str(resp.status_code))
            resp = client.post("/api/storage/raid", json={"md": "md0", "disks": ["/dev/sdb2"]}, headers=admin)
            check("one disk → 422 (pydantic)", resp.status_code == 422, str(resp.status_code))
            resp = client.get("/api/storage/raid/notanarray", headers=admin)
            check("invalid detail md → 422", resp.status_code == 422, str(resp.status_code))

            # Helper failure mapping: code 3 → 404, code 4 → 502.
            raid_service.create_raid1 = lambda md, disks: (_ for _ in ()).throw(  # type: ignore[assignment]
                raid_service.RaidHelperError("array already exists: /dev/md0", code=3)
            )
            resp = client.post(
                "/api/storage/raid", json={"md": "md0", "disks": ["/dev/sdb2", "/dev/sdc2"]}, headers=admin
            )
            check("helper code 3 → 404", resp.status_code == 404, str(resp.status_code))
            raid_service.create_raid1 = lambda md, disks: (_ for _ in ()).throw(  # type: ignore[assignment]
                raid_service.RaidHelperError("mdadm failed", code=4)
            )
            resp = client.post(
                "/api/storage/raid", json={"md": "md0", "disks": ["/dev/sdb2", "/dev/sdc2"]}, headers=admin
            )
            check("helper code 4 → 502", resp.status_code == 502, str(resp.status_code))
        finally:
            raid_service.create_raid1 = real_create  # type: ignore[assignment]
            raid_service.stop_array = real_stop  # type: ignore[assignment]
            raid_service.array_detail = real_detail  # type: ignore[assignment]

        print("guard — no shell=True in RAID write path")
        import ast

        def _shell_true_calls(path: Path) -> list[int]:
            """Line numbers of subprocess calls with shell=True (AST, not text)."""
            tree = ast.parse(path.read_text(encoding="utf-8"))
            hits = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = getattr(func, "attr", None) or getattr(func, "id", None)
                if name in {"run", "Popen", "call", "check_output", "check_call", "getoutput", "getstatusoutput"}:
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            hits.append(node.lineno)
            return hits

        check(
            "raid_service has no shell=True",
            _shell_true_calls(ROOT / "backend" / "services" / "raid_service.py") == [],
            str(_shell_true_calls(ROOT / "backend" / "services" / "raid_service.py")),
        )
        router_source = (ROOT / "backend" / "routers" / "storage.py").read_text(encoding="utf-8")
        raid_section = (
            router_source.split("# ── RAID1 array lifecycle")[1]
            if "# ── RAID1 array lifecycle" in router_source
            else ""
        )
        check("raid router section has no shell=True", "shell=True" not in raid_section)
        check("raid router never calls mdadm directly", "mdadm" not in raid_section.replace("mdadm --detail", ""))

    except Exception as exc:  # noqa: BLE001 — report and fail loudly
        import traceback

        traceback.print_exc()
        check(f"unexpected exception: {exc}", False)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} RAID API check(s) failed")
        return 1
    print("All RAID API checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
