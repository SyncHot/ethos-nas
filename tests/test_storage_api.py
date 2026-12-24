#!/usr/bin/env python3
"""End-to-end test — Storage API admin gating (#115 TG1).

Runs the real app in-process with a temp data dir (the pattern of
tests/test_moments_api.py): tokens are minted with the test JWT secret, so
no PAM account is needed. The storage *service* layer (USB partition/mount
ops) is covered e2e by tests/test_usb_partition.py — this file guards only
the router's authZ gate in backend/routers/storage.py:

  A. Auth — no JWT → 401 on /api/storage/* (JWT middleware in main.py).
  B. Admin gate — a valid non-admin token gets 403 on every require_admin
     route (usb mount/unmount/format/relabel/partition/delete-partition/init,
     snapshots list/items/browse/restore/ops/rollback). FastAPI resolves
     dependencies before body validation, so the 403 is deterministic even
     with placeholder bodies — and no handler side effect can run.
  C. Admin passes — an admin token clears the same gate: GET /snapshots →
     200, and POST /usb/mount reaches the handler (a nonexistent device is
     a clean 400 UsbMountError, never a 403).
  D. Boundary — non-admin tokens still reach the non-gated read endpoints
     (GET /partitions → 200): gating is per-route, not per-router.

Self-cleaning: throwaway DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_storage_api.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-storage-"))

# Isolate state before any backend import resolves settings.DATA_DIR.
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "storage-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402

client = TestClient(app)

# A device that cannot exist on any test host — the handler must reject it
# with a clean 400 long before touching fstab/mount.
FAKE_DEVICE = "/dev/sdz-ethos-test-only"


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def hdrs(username: str, role: str = "user") -> dict:
    token = _create_token("1", username, role)
    return {"Authorization": "Bearer " + token}


# Every require_admin route in backend/routers/storage.py. Bodies are
# placeholders: require_admin runs before body validation, so a non-admin
# probe can never reach the handler (and an admin probe only uses the safe
# GET /snapshots + the fake-device mount below).
ADMIN_GATED = [
    ("POST", "/api/storage/usb/mount", {"device": FAKE_DEVICE}),
    ("POST", "/api/storage/usb/unmount", {"device": FAKE_DEVICE}),
    ("POST", "/api/storage/usb/format", {"device": FAKE_DEVICE}),
    ("POST", "/api/storage/usb/relabel", {"device": FAKE_DEVICE, "label": "x"}),
    ("POST", "/api/storage/usb/partition", {"device": FAKE_DEVICE}),
    ("POST", "/api/storage/usb/delete-partition", {"device": FAKE_DEVICE}),
    ("POST", "/api/storage/usb/init", {"device": FAKE_DEVICE}),
    ("GET", "/api/storage/snapshots", None),
    ("GET", "/api/storage/snapshots/items?mountpoint=/", None),
    ("GET", "/api/storage/snapshots/browse?mountpoint=/&snapshot=x", None),
    (
        "POST",
        "/api/storage/snapshots/restore",
        {"mountpoint": "/", "snapshot": "x", "paths": ["/etc/passwd"], "dest": "/tmp/x"},
    ),
    ("GET", "/api/storage/snapshots/ops/nonexistent-op", None),
    ("POST", "/api/storage/snapshots/rollback", {"mountpoint": "/", "snapshot": "x", "confirm": True}),
]


def test_auth() -> int:
    """A. No JWT → 401 (the middleware, before any router logic)."""
    print("\n[A — auth required]")
    failures = 0
    for method, url in [("GET", "/api/storage/partitions"), ("GET", "/api/storage/snapshots")]:
        r = client.request(method, url)
        if not check(f"{method} {url.split('?')[0]} without JWT → 401", r.status_code == 401, f"HTTP {r.status_code}"):
            failures += 1
    return failures


def test_admin_gate() -> int:
    """B. Non-admin token → 403 on every require_admin route."""
    print("\n[B — non-admin blocked from admin-gated routes]")
    failures = 0
    hdr = hdrs("storage-guest")
    for method, url, body in ADMIN_GATED:
        r = client.request(method, url, json=body, headers=hdr)
        label = f"{method} {url.split('?')[0]}"
        if not check(f"{label} → 403 for non-admin", r.status_code == 403, f"HTTP {r.status_code}"):
            failures += 1
    return failures


def test_admin_passes() -> int:
    """C. Admin token clears the gate (read-only list + fake-device mount)."""
    print("\n[C — admin passes the gate]")
    failures = 0
    hdr = hdrs("storage-admin", role="admin")

    r = client.get("/api/storage/snapshots", headers=hdr)
    body = r.json() if r.status_code == 200 else {}
    if not check(
        "GET /snapshots → 200 with a volumes list",
        r.status_code == 200 and isinstance(body.get("volumes"), list),
        f"HTTP {r.status_code} {str(body)[:160]}",
    ):
        failures += 1

    # The gate lets the admin through to the handler; the handler then rejects
    # the nonexistent device with a clean 400 (UsbMountError), never a 403.
    r = client.post("/api/storage/usb/mount", json={"device": FAKE_DEVICE}, headers=hdr)
    if not check(
        "POST /usb/mount (admin, fake device) → not 403; handler rejects with 400",
        r.status_code == 400,
        f"HTTP {r.status_code} {str(r.json())[:160]}",
    ):
        failures += 1
    return failures


def test_boundary() -> int:
    """D. Non-gated reads stay reachable for plain users."""
    print("\n[D — per-route gating boundary]")
    failures = 0
    r = client.get("/api/storage/partitions", headers=hdrs("storage-guest"))
    body = r.json() if r.status_code == 200 else {}
    if not check(
        "GET /partitions → 200 for non-admin (not admin-gated)",
        r.status_code == 200 and isinstance(body.get("partitions"), list),
        f"HTTP {r.status_code}",
    ):
        failures += 1
    return failures


def test_missing_filesystems() -> int:
    """E. GET /usb reports missing mkfs tools additively (#402).

    `missing_filesystems` is a list of {value, tool, apt}; `supported_filesystems`
    keeps its existing shape (list of {name, value, max_label}) for old clients.
    """
    print("\n[E — missing-filesystems hint payload (#402)]")
    failures = 0
    r = client.get("/api/storage/usb", headers=hdrs("storage-guest"))
    body = r.json() if r.status_code == 200 else {}
    if not check("GET /usb → 200", r.status_code == 200, f"HTTP {r.status_code}"):
        return failures + 1

    supported = body.get("supported_filesystems")
    supported_ok = (
        isinstance(supported, list)
        and all(isinstance(item, dict) and {"name", "value", "max_label"} <= set(item) for item in supported)
    )
    if not check(
        "supported_filesystems keeps its shape (list of name/value/max_label)",
        supported_ok,
        str(supported)[:160],
    ):
        failures += 1

    missing = body.get("missing_filesystems")
    if not check(
        "missing_filesystems present as a list",
        isinstance(missing, list),
        str(missing)[:160],
    ):
        return failures + 1
    assert isinstance(missing, list)  # narrow for the type checker

    shape_ok = all(isinstance(item, dict) and {"value", "tool", "apt"} <= set(item) for item in missing)
    if not check("every missing entry has value/tool/apt", shape_ok, str(missing)[:160]):
        failures += 1

    # Consistency: a filesystem listed as missing must NOT be in supported.
    if isinstance(supported, list):
        supported_values = {item.get("value") for item in supported if isinstance(item, dict)}
        overlap = supported_values & {item.get("value") for item in missing if isinstance(item, dict)}
        if not check("missing and supported never overlap", not overlap, str(overlap)):
            failures += 1
    return failures


def main() -> int:
    failures = 0
    try:
        failures += test_auth()
        failures += test_admin_gate()
        failures += test_admin_passes()
        failures += test_boundary()
        failures += test_missing_filesystems()
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    print(f"\n{'PASS' if failures == 0 else 'FAIL'} — {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
