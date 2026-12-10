#!/usr/bin/env python3
"""Authorization gaps closed by the 2026-12 audit (S3/S4/S5).

Runs the real app in-process with a temp data dir. No PAM needed: tokens are
minted directly with the test JWT secret, so the checks exercise exactly the
role boundary that matters:

  * health-monitor config/check-now are admin-only (a non-admin must not be
    able to silently disable NAS alerting), while /status stays readable,
  * Docker read endpoints are admin-only (container names, mount paths and
    image inventory are host recon material),
  * file mutation events are tagged with the acting account and the WS
    transport delivers them only to that account (no cross-account path leak).
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-authz-gaps-"))

os.environ.update({
    "ETHOS_DATA_DIR": str(DATA),
    "ETHOS_JWT_SECRET": "authz-gaps-test-secret",
    "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
})
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402

def _hdr(token):
    return {"Authorization": "Bearer " + token}

ADMIN_HDRS = _hdr(_create_token("1", "auditadmin", "admin"))
USER_HDRS = _hdr(_create_token("2", "audituser", "user"))

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


client = TestClient(app)

print("health monitor (S3)")
r = client.get("/api/health/status", headers=USER_HDRS)
check("non-admin can read health status", r.status_code == 200, str(r.status_code))
r = client.put("/api/health/config", headers=USER_HDRS, json={"disk_warn_percent": 100})
check("non-admin cannot change health config (403)", r.status_code == 403, str(r.status_code))
r = client.delete("/api/health/config", headers=USER_HDRS)
check("non-admin cannot reset health config (403)", r.status_code == 403, str(r.status_code))
r = client.post("/api/health/check-now", headers=USER_HDRS)
check("non-admin cannot trigger check-now (403)", r.status_code == 403, str(r.status_code))
r = client.put("/api/health/config", headers=ADMIN_HDRS, json={"not_a_key": 1})
check("admin reaches the config endpoint (not 403)", r.status_code != 403, str(r.status_code))

print("docker reads (S4)")
for path in ("/api/containers", "/api/images", "/api/volumes",
             "/api/compose/projects", "/api/docker/engine"):
    r = client.get(path, headers=USER_HDRS)
    check(f"non-admin GET {path} is 403", r.status_code == 403, str(r.status_code))
for path in ("/api/containers", "/api/images", "/api/volumes",
             "/api/compose/projects", "/api/docker/engine"):
    r = client.get(path, headers=ADMIN_HDRS)
    check(f"admin GET {path} is not 403", r.status_code != 403, str(r.status_code))

print("file mutation events are per-account (S5)")
from backend.services import files_service, path_scope  # noqa: E402
from backend.routers.file_events_ws import _ws_manager  # noqa: E402


class FakeSocket:
    def __init__(self, name):
        self.name = name
        self.received = []

    async def accept(self):
        pass

    async def send_text(self, text):
        self.received.append(text)


async def _manager_checks():
    alice, bob = FakeSocket("alice"), FakeSocket("bob")
    await _ws_manager.connect(alice, "alice")  # type: ignore[arg-type]
    await _ws_manager.connect(bob, "bob")  # type: ignore[arg-type]
    try:
        await _ws_manager.broadcast({"action": "upload", "path": "/home/alice/secret.jpg",
                                     "items": [], "user": "alice"})
        check("owner receives their own mutation event", len(alice.received) == 1,
              str(alice.received))
        check("other account receives nothing", bob.received == [], str(bob.received))
        await _ws_manager.broadcast({"action": "upload", "path": "/mnt/share/x.bin",
                                     "items": [], "user": ""})
        check("untagged system event still reaches everyone",
              len(alice.received) == 2 and len(bob.received) == 1,
              f"alice={len(alice.received)} bob={len(bob.received)}")
    finally:
        _ws_manager.disconnect(alice)  # type: ignore[arg-type]
        _ws_manager.disconnect(bob)  # type: ignore[arg-type]


asyncio.run(_manager_checks())

# broadcast_mutation must tag the event with the request-scoped identity.
with path_scope.identity_scope("carol", "user"):
    captured = []
    files_service.on_broadcast(captured.append)
    try:
        files_service.broadcast_mutation("delete", "/home/carol/old.txt")
    finally:
        # unregister the probe so later tests are not affected
        files_service._broadcast_callbacks.remove(captured.append)
    check("broadcast_mutation tags the acting username",
          captured and captured[0].get("user") == "carol", str(captured))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
