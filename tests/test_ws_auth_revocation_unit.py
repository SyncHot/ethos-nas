"""Unit tests for WebSocket auth revocation (issue #1158)."""

import asyncio
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-ws-auth-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = "unit-test-secret"

from backend.routers.auth import _create_token  # noqa: E402
from backend.services import json_store, session_service, users_store  # noqa: E402
from backend.services.ws_auth import authorize_ws_token  # noqa: E402

USER_PATH = DATA_DIR / "users.json"


def _write_user(status="active", epoch=1, role="admin"):
    json_store.get(USER_PATH, list).save(
        [
            {
                "id": "1",
                "username": "marcin",
                "role": role,
                "status": status,
                "token_epoch": epoch,
            }
        ]
    )
    users_store._invalidate_cache()


class MockWS:
    def __init__(self, token):
        self.query_params = {"token": token}
        self.cookies = {}
        self.closed_code = None

    async def close(self, code=1000, reason=""):
        self.closed_code = code


def _token(role="admin", epoch=1):
    jti = uuid.uuid4().hex
    token = _create_token("1", "marcin", role, epoch, jti=jti)
    session_service.register(jti, "1", "marcin", device="test", ip="127.0.0.1")
    return token, jti


def test_valid_admin_token_is_accepted():
    _write_user()
    token, _ = _token()
    ws = MockWS(token)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is not None
    assert payload["username"] == "marcin"
    assert ws.closed_code is None


def test_revoked_session_is_rejected():
    _write_user()
    token, jti = _token()
    session_service.revoke(jti, "marcin")
    ws = MockWS(token)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is None
    assert ws.closed_code == 4001


def test_disabled_account_is_rejected():
    _write_user(status="disabled")
    token, _ = _token()
    ws = MockWS(token)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is None
    assert ws.closed_code == 4001


def test_epoch_mismatch_is_rejected():
    _write_user(epoch=2)
    token, _ = _token(epoch=1)
    ws = MockWS(token)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is None
    assert ws.closed_code == 4001


def test_non_admin_role_is_rejected():
    _write_user(role="user")
    token, _ = _token(role="admin")
    ws = MockWS(token)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is None
    assert ws.closed_code == 4003


def test_invalid_signature_is_rejected():
    _write_user()
    token, _ = _token()
    bad = token[:-4] + "AAAA"
    ws = MockWS(bad)
    payload = asyncio.run(authorize_ws_token(ws, required_role="admin"))
    assert payload is None
    assert ws.closed_code == 4001


def main():
    try:
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
                print(f"PASS {name}")
    finally:
        shutil.rmtree(DATA_DIR, ignore_errors=True)
    print("All WS auth unit tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
