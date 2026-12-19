#!/usr/bin/env python3
"""API tests for /api/groups (#183): admin-only Linux group management.

The root helper is replaced with a stub (ETHOS_USER_ACCOUNTS_HELPER), so no
Linux group is touched. Covers authZ (non-admin → 403), the happy path for
create/list/membership and that invalid names never reach the helper.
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
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-groups-api-"))
STUB_DIR = Path(tempfile.mkdtemp(prefix="ethos-groups-stub-"))
STUB_LOG = STUB_DIR / "calls.jsonl"
STUB = STUB_DIR / "ethos-user-accounts"
STUB.write_text(
    """#!/usr/bin/env python3
import json, os, sys
request = json.loads(sys.stdin.read())
with open(os.environ["ETHOS_USER_ACCOUNTS_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(request) + "\\n")
action = request.get("action")
if action == "list_groups":
    print(json.dumps({"ok": True, "groups": [
        {"name": "staff", "gid": 1001, "members": ["alice"], "manageable": True},
        {"name": "docker", "gid": 999, "members": [], "manageable": False},
    ]}))
elif action == "create_group":
    print(json.dumps({"ok": True, "name": request.get("name"), "gid": 1500}))
else:
    print(json.dumps({"ok": True, "username": request.get("username"),
                      "group": request.get("group")}))
""",
    encoding="utf-8",
)
STUB.chmod(0o755)

SECRET = "groups-api-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
os.environ["ETHOS_USER_ACCOUNTS_HELPER"] = str(STUB)
os.environ["ETHOS_USER_ACCOUNTS_STUB_LOG"] = str(STUB_LOG)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import users_store  # noqa: E402

ADMIN = "ethostestadmin"
ALICE = "ethostestalice"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str = ADMIN, uid: str = "1", epoch: int = 0) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": uid,
                "username": username,
                "role": role,
                # Audit S8: the middleware rejects a token whose `e` claim does not
                # match the account's current token_epoch (bumped on password change).
                "e": epoch,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _calls() -> list[dict]:
    if not STUB_LOG.exists():
        return []
    return [json.loads(line) for line in STUB_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]


def _clear_calls() -> None:
    if STUB_LOG.exists():
        STUB_LOG.unlink()


def main() -> int:
    users_store.save(
        [
            {
                "id": "1",
                "username": ADMIN,
                "role": "admin",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "last_login": None,
                "source": "test",
                "api_key": "",
            }
        ]
    )

    client = TestClient(app)
    admin_headers = {"Authorization": f"Bearer {_token('admin')}"}
    user_headers = {"Authorization": f"Bearer {_token('user', username=ALICE, uid='2')}"}

    # ── authZ ───────────────────────────────────────────────────────────
    for method, path in (
        ("get", "/api/groups"),
        ("post", "/api/groups"),
        ("delete", "/api/groups/staff"),
        ("post", "/api/groups/staff/members"),
        ("delete", "/api/groups/staff/members/alice"),
    ):
        response = client.request(method, path, json={"name": "x", "username": ALICE}, headers=user_headers)
        check(f"non-admin {method.upper()} {path} is rejected", response.status_code == 403, str(response.status_code))
    check("rejected non-admin requests never reach the helper", not _calls())

    # ── admin happy path ────────────────────────────────────────────────
    response = client.get("/api/groups", headers=admin_headers)
    check(
        "admin lists groups",
        response.status_code == 200 and any(g["name"] == "staff" for g in response.json().get("groups", [])),
        str(response.status_code),
    )

    _clear_calls()
    response = client.post("/api/groups", json={"name": "photographers"}, headers=admin_headers)
    check(
        "admin creates a group",
        response.status_code == 201
        and any(c.get("action") == "create_group" and c.get("name") == "photographers" for c in _calls()),
        str(response.status_code),
    )

    _clear_calls()
    response = client.post("/api/groups/photographers/members", json={"username": ALICE}, headers=admin_headers)
    check(
        "admin adds a member",
        response.status_code == 200
        and any(
            c.get("action") == "add_user_to_group" and c.get("username") == ALICE and c.get("group") == "photographers"
            for c in _calls()
        ),
        str(response.status_code),
    )

    _clear_calls()
    response = client.delete("/api/groups/photographers/members/" + ALICE, headers=admin_headers)
    check(
        "admin removes a member",
        response.status_code == 200
        and any(
            c.get("action") == "remove_user_from_group"
            and c.get("username") == ALICE
            and c.get("group") == "photographers"
            for c in _calls()
        ),
        str(response.status_code),
    )

    _clear_calls()
    response = client.delete("/api/groups/photographers", headers=admin_headers)
    check(
        "admin deletes a group",
        response.status_code == 200
        and any(c.get("action") == "delete_group" and c.get("name") == "photographers" for c in _calls()),
        str(response.status_code),
    )

    # ── validation never reaches the helper ─────────────────────────────
    _clear_calls()
    for payload, label in (
        ({"name": "Bad-Name"}, "uppercase group name"),
        ({"name": "ethos-nas"}, "reserved group name"),
        ({"name": "ok", "gid": 2000}, "extra field"),
    ):
        response = client.post("/api/groups", json=payload, headers=admin_headers)
        check(f"invalid create request is rejected ({label})", response.status_code == 422, str(response.status_code))
    check("invalid requests never reach the helper", not _calls())

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
