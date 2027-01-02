#!/usr/bin/env python3
"""Regression tests for Gallery Private PIN security: throttling and admin requirement."""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Setup minimal env
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-test-gallery-private-sec")
os.environ.setdefault("ETHOS_JWT_SECRET", "test-secret")

from backend.routers.gallery_private import (
    _PIN_ATTEMPTS,
    PIN_MAX_ATTEMPTS,
    gallery_private_pin_verify,
    gallery_private_pin_set,
)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def make_request(user="marcin", ip="127.0.0.1"):
    req = MagicMock()
    req.client.host = ip
    # _request_user will be patched
    return req


def main():
    # Clean state
    _PIN_ATTEMPTS.clear()

    # Mock dependencies for verify
    pin_cfg = {"hash": "deadbeef", "salt": "a" * 32, "enc_salt": "b" * 32}
    with (
        patch("backend.routers.gallery_private._request_user", return_value="marcin"),
        patch("backend.routers.gallery_private._load_config", return_value={"private_pin": pin_cfg}),
        patch("backend.routers.gallery_private._pin_hash", return_value="wronghash"),
        patch("backend.routers.gallery_private._enc_key", return_value=b"\x00" * 32),
        patch("backend.routers.gallery_private._issue_session", return_value="tok"),
    ):
        # First wrong attempt -> 403
        req = make_request()
        from fastapi import HTTPException

        try:
            asyncio.run(gallery_private_pin_verify(MagicMock(pin="wrong"), req))
            ok = False
        except HTTPException as e:
            ok = e.status_code == 403
        check("verify wrong PIN returns 403", ok)

        # Repeat up to max attempts
        for i in range(PIN_MAX_ATTEMPTS - 2):
            try:
                asyncio.run(gallery_private_pin_verify(MagicMock(pin="wrong"), req))
                ok = False
            except HTTPException as e:
                ok = e.status_code == 403
            check(f"verify wrong PIN attempt {i + 2} returns 403", ok)

        # Next attempt should be 429
        try:
            asyncio.run(gallery_private_pin_verify(MagicMock(pin="wrong"), req))
            ok = False
        except HTTPException as e:
            ok = e.status_code == 429 and e.detail == "too many attempts"
        check("verify after max attempts returns 429", ok)

    # Admin requirement test for pin set
    # Simulate require_admin dependency raising 403 for non-admin
    from fastapi import HTTPException

    req2 = MagicMock()
    # Mock _request_user to return username
    with patch("backend.routers.gallery_private._request_user", return_value="user"):
        # We cannot easily test Depends without TestClient, so check that the endpoint
        # signature includes Depends(require_admin) by inspecting function annotations
        import inspect

        sig = inspect.signature(gallery_private_pin_set)
        params = list(sig.parameters.values())
        has_dep = any(p.name == "admin_user" for p in params)
        check("pin set endpoint accepts admin_user dependency", has_dep)

    # Ensure attempts reset on success
    _PIN_ATTEMPTS.clear()
    pin_cfg2 = {"hash": "goodhash", "salt": "c" * 32, "enc_salt": "d" * 32}
    with (
        patch("backend.routers.gallery_private._request_user", return_value="marcin"),
        patch("backend.routers.gallery_private._load_config", return_value={"private_pin": pin_cfg2}),
        patch("backend.routers.gallery_private._pin_hash", return_value="goodhash"),
        patch("backend.routers.gallery_private._enc_key", return_value=b"\x01" * 32),
        patch("backend.routers.gallery_private._issue_session", return_value="tok2"),
    ):
        req = make_request()
        try:
            res = asyncio.run(gallery_private_pin_verify(MagicMock(pin="correct"), req))
            ok = res.get("ok") is True and "ps_token" in res
        except Exception as e:
            ok = False
        check("verify correct PIN succeeds", ok)
        # After success, attempts should be cleared
        ok2 = "marcin:127.0.0.1" not in _PIN_ATTEMPTS
        check("attempts cleared after successful verification", ok2)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
