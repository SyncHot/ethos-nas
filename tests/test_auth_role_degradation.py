#!/usr/bin/env python3
"""Regression tests for role degradation (issue #1136).

Ensures that endpoints use the current role from the user registry
instead of the stale role embedded in the JWT payload.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-role-degradation-"))
SECRET = "role-degradation-test-secret"

os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.main import app
from backend.routers.auth import _create_token
from backend.services import users_store
from backend.routers.packages import _proxy_identity

USER = "degrade_user"
ADMIN = "degrade_admin"


def _seed_users():
    users_store.save(
        [
            {
                "id": "1",
                "username": USER,
                "role": "admin",
                "status": users_store.STATUS_ACTIVE,
                "created_at": "2026-12-19T00:00:00Z",
                "last_login": None,
            },
            {
                "id": "2",
                "username": ADMIN,
                "role": "admin",
                "status": users_store.STATUS_ACTIVE,
                "created_at": "2026-12-19T00:00:00Z",
                "last_login": None,
            },
        ]
    )


def _make_token(username, role):
    record = users_store.find_username(username)
    uid = record.get("id", "1") if record else "1"
    epoch = users_store.token_epoch_of(record or {})
    return _create_token(uid, username, role, epoch)


def _set_role(username, role):
    def mut(users):
        for u in users:
            if u.get("username") == username:
                u["role"] = role
                break

    users_store.update(mut)


def main():
    _seed_users()
    client = TestClient(app)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if not ok else ''}")

    # 1. /auth/me returns current role after degradation
    token_admin = _make_token(USER, "admin")
    # Change role in registry to user
    _set_role(USER, "user")
    res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_admin}"})
    try:
        data = res.json()
    except Exception:
        data = {}
    check(
        "/auth/me reflects degraded role",
        res.status_code == 200 and data.get("role") == "user",
        f"status={res.status_code} role={data.get('role')}",
    )

    # 2. webauthn policy require rejects stale admin token
    # Restore admin role for test
    _set_role(USER, "admin")
    token_stale_admin = _make_token(USER, "admin")
    # Degrade again
    _set_role(USER, "user")
    res = client.post(
        "/api/auth/webauthn/policy/require",
        headers={"Authorization": f"Bearer {token_stale_admin}"},
        json={"username": USER, "require": True},
    )
    check("webauthn policy require rejects degraded admin token", res.status_code == 403, f"status={res.status_code}")

    # 3. packages _proxy_identity uses current role from request.state
    from starlette.requests import Request
    from starlette.datastructures import Headers

    # Simulate middleware-populated state
    req = Request(scope={"type": "http", "headers": []})
    req.state.current_user = {"username": USER, "role": "user"}
    username, role = _proxy_identity(req)
    check(
        "_proxy_identity returns degraded role from state",
        username == USER and role == "user",
        f"username={username} role={role}",
    )

    # 4. packages proxy endpoint denies access when role degraded
    from backend.services import packages_store

    pkg_id = "testpkg"
    # Add a minimal native package with user_access false
    packages_store.add_package(
        {
            "id": pkg_id,
            "trust": "pinned",
            "user_access": False,
            "ui": {"mode": "native", "port": 9999},
        }
    )
    # Use token with stale admin role, but state will be user
    token_for_proxy = _make_token(ADMIN, "admin")
    # Degrade admin user
    _set_role(ADMIN, "user")
    # Now request should be denied because role is user and user_access is false
    res = client.get(f"/api/packages/{pkg_id}/proxy/health", headers={"Authorization": f"Bearer {token_for_proxy}"})
    # Expected 403 due to role check
    check("packages proxy denies degraded admin", res.status_code == 403, f"status={res.status_code}")

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
