#!/usr/bin/env python3
"""Hot spare parity tests for issue #658.

Checks spare assignment store, auto-rebuild logic, and API endpoints.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-hotspare-test-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = "test-secret"
sys.path.insert(0, str(ROOT))

from backend.services import raid_service

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main():
    print("hot spare — store")
    # Initially empty
    sp = raid_service.get_spare_assignments("md0")
    check("empty spare list", sp == [], str(sp))

    # Set spares
    raid_service.set_spare_assignments("md0", ["/dev/sdc1", "/dev/sdd1"])
    sp = raid_service.get_spare_assignments("md0")
    check("spare list saved", sp == ["/dev/sdc1", "/dev/sdd1"], str(sp))

    # Invalid disk rejected
    try:
        raid_service.set_spare_assignments("md0", ["not-a-disk"])
        check("invalid disk rejected", False)
    except ValueError:
        check("invalid disk rejected", True)

    print("hot spare — auto rebuild simulation")
    # Simulate degraded mdstat
    mdstat = """Personalities : [raid1]
md0 : active raid1 sda2[0] sdb2[1](F)
      195310144 blocks super 1.2 [2/2] [U_]
unused devices: <none>
"""
    tmp = Path(tempfile.mkdtemp()) / "mdstat"
    tmp.write_text(mdstat)
    # We cannot actually run mdadm --manage here, but check_degradation should not crash
    try:
        raid_service.check_degradation(tmp)
        check("check_degradation does not crash with spares", True)
    except Exception as e:
        check("check_degradation does not crash with spares", False, str(e))

    print("hot spare — API")
    from fastapi.testclient import TestClient
    from backend.main import app
    import base64, hmac, hashlib, time

    def token():
        def enc(d): return base64.urlsafe_b64encode(d).decode().rstrip("=")
        h = enc(json.dumps({"alg":"HS256","typ":"JWT"}).encode())
        p = enc(json.dumps({"sub":"t","username":"t","role":"admin","exp":int(time.time())+3600,"iat":int(time.time())}).encode())
        s = enc(hmac.new(b"test-secret", f"{h}.{p}".encode(), hashlib.sha256).digest())
        return f"{h}.{p}.{s}"

    client = TestClient(app)
    resp = client.post("/api/storage/raid/spare", headers={"Authorization": f"Bearer {token()}"}, json={"md":"md1","disks":["/dev/sde1"]})
    check("POST spare endpoint 200", resp.status_code == 200, str(resp.status_code))
    if resp.status_code == 200:
        body = resp.json()
        check("spare saved via API", body.get("spares") == ["/dev/sde1"], str(body))

    resp2 = client.get("/api/storage/raid/md1/spare", headers={"Authorization": f"Bearer {token()}"})
    check("GET spare endpoint 200", resp2.status_code == 200, str(resp2.status_code))
    if resp2.status_code == 200:
        check("GET spare returns saved", resp2.json().get("spares") == ["/dev/sde1"], str(resp2.json()))

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("All hot spare checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())