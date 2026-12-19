#!/usr/bin/env python3
"""RAID status service (issue #143) — /proc/mdstat parsing + the API smoke.

The parser is a pure function of file text, so fixtures never touch /proc. The
API section boots the app with a throwaway DATA_DIR and checks that
``GET /api/smart/raid`` answers 200 (and is not shadowed by ``/{device}``).

Run:  .venv/bin/python tests/test_smart_raid.py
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
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-raid-data-"))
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


HEALTHY_MDSTAT = """Personalities : [raid1] [raid6] [raid5] [raid4]
md0 : active raid1 sda2[0] sdb2[1]
      195310144 blocks super 1.2 [2/2] [UU]
      bitmap: 0/1 pages [0KB], 65536KB chunk

unused devices: <none>
"""

DEGRADED_MDSTAT = """Personalities : [raid1]
md0 : active raid1 sda2[0] sdb2[1](F)
      195310144 blocks super 1.2 [2/2] [U_]

md1 : inactive sdc1[2](S)
      3906764800 blocks super 1.2 256K chunk [2/2] [UU]

unused devices: <none>
"""

SPARE_MDSTAT = """Personalities : [raid5]
md3 : active raid5 sda[0] sdb[1] sdc[2](S)
      11716933632 blocks super 1.2 level 5, 512K chunk, 5 active logically [3/3] [UUU]

unused devices: <none>
"""


def main() -> int:
    try:
        print("raid service — mdstat parsing")

        arrays = raid_service.parse_mdstat(HEALTHY_MDSTAT)
        check("one array parsed", len(arrays) == 1, str(len(arrays)))
        arr = arrays[0]
        check("name/level/state", (arr["name"], arr["level"], arr["state"]) == ("md0", "raid1", "active"), str(arr))
        check(
            "members parsed with slots",
            [m["device"] for m in arr["members"]] == ["sda2", "sdb2"] and [m["slot"] for m in arr["members"]] == [0, 1],
            str(arr["members"]),
        )
        check("healthy array not degraded", arr["degraded"] is False)
        check("size from blocks (KiB)", arr["size_bytes"] == 195310144 * 1024, str(arr["size_bytes"]))
        check("disk counts", (arr["active_disks"], arr["total_disks"]) == (2, 2))

        arrays = raid_service.parse_mdstat(DEGRADED_MDSTAT)
        check("two arrays parsed", len(arrays) == 2, str(len(arrays)))
        md0, md1 = arrays
        check("faulty member flagged", md0["members"][1]["role"] == "faulty", str(md0["members"]))
        check("array with (F) member is degraded", md0["degraded"] is True)
        check("status-flag _ marks degraded", "_" in md0["status_flags"])
        check("inactive array not degraded", md1["state"] == "inactive" and md1["degraded"] is False)
        check("spare member role", md1["members"][0]["role"] == "spare", str(md1["members"]))

        arrays = raid_service.parse_mdstat(SPARE_MDSTAT)
        arr = arrays[0]
        check("raid5 with spare stays healthy", arr["degraded"] is False, str(arr))
        check("spare role on raid5", any(m["role"] == "spare" for m in arr["members"]))

        check("empty mdstat → no arrays", raid_service.parse_mdstat("") == [])
        check("garbage lines skipped", raid_service.parse_mdstat("!!! nonsense\n") == [])

        print("raid service — get_raid_status")
        with tempfile.TemporaryDirectory(prefix="ethos-raid-") as tmp:
            missing = Path(tmp) / "mdstat"
            status = raid_service.get_raid_status(mdstat_path=missing)
            check(
                "missing mdstat → graceful empty",
                status["mdstat_available"] is False and status["arrays"] == [] and status["total"] == 0,
                str(status),
            )

            fake = Path(tmp) / "mdstat"
            fake.write_text(HEALTHY_MDSTAT, encoding="utf-8")
            status = raid_service.get_raid_status(mdstat_path=fake)
            check(
                "readable mdstat → arrays served",
                status["mdstat_available"] is True and status["total"] == 1,
                str(status),
            )
            check("mdadm_installed is a bool", isinstance(status["mdadm_installed"], bool))

        print("raid service — GET /api/smart/raid")
        from fastapi.testclient import TestClient  # noqa: E402
        from backend.main import app  # noqa: E402

        def _admin_token() -> str:
            def enc(data: bytes) -> str:
                return base64.urlsafe_b64encode(data).decode().rstrip("=")

            header = enc(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
            payload = enc(
                json.dumps(
                    {
                        "sub": "raidtest",
                        "username": "raidtest",
                        "role": "admin",
                        "exp": int(time.time()) + 3600,
                        "iat": int(time.time()),
                    }
                ).encode()
            )
            sig = enc(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
            return f"{header}.{payload}.{sig}"

        client = TestClient(app)
        anon = client.get("/api/smart/raid")
        check("anonymous request is rejected", anon.status_code == 401, str(anon.status_code))

        resp = client.get("/api/smart/raid", headers={"Authorization": f"Bearer {_admin_token()}"})
        check("endpoint answers 200", resp.status_code == 200, resp.text[:200])
        body = resp.json() if resp.status_code == 200 else {}
        check("payload shape", set(body) >= {"mdadm_installed", "mdstat_available", "arrays", "total"}, str(body))
        check("'raid' is not read as a device name", isinstance(body.get("arrays"), list))

    except Exception as exc:  # noqa: BLE001 — report and fail loudly
        check(f"unexpected exception: {exc}", False)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} RAID check(s) failed")
        return 1
    print("All RAID checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
