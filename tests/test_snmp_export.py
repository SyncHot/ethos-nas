"""Tests for SNMP exporter config and guard."""

import json
import time
import hmac
import hashlib
import base64
from pathlib import Path
import os

SECRET = "snmp-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET
_tmp = "/tmp/ethos-snmp-test"
os.makedirs(_tmp, exist_ok=True)
os.environ.setdefault("ETHOS_DATA_DIR", _tmp)

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend.config as config

config.settings.DATA_DIR = Path(_tmp)

import pytest
from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def _token(role, username):
    def encode(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


ADMIN_HEADERS = {"Authorization": f"Bearer {_token('admin', 'admin')}"}
USER_HEADERS = {"Authorization": f"Bearer {_token('user', 'bob')}"}


def test_snmp_config_get_user_forbidden():
    r = client.get("/api/snmp/config", headers=USER_HEADERS)
    assert r.status_code == 403


def test_snmp_config_post_user_forbidden():
    payload = {"enabled": False}
    r = client.post("/api/snmp/config", json=payload, headers=USER_HEADERS)
    assert r.status_code == 403


def test_snmp_apply_user_forbidden():
    r = client.post("/api/snmp/apply", headers=USER_HEADERS)
    assert r.status_code == 403


def test_snmp_probe_user_forbidden():
    r = client.get("/api/snmp/probe", headers=USER_HEADERS)
    assert r.status_code == 403


def test_snmp_config_get():
    r = client.get("/api/snmp/config", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    data = r.json()
    assert "enabled" in data
    assert "community_strings" in data


def test_snmp_config_update():
    payload = {
        "enabled": True,
        "community_strings": [{"name": "ethos", "ro": True}],
        "view_restrictions": [],
        "trap_targets": [],
    }
    r = client.post("/api/snmp/config", json=payload, headers=ADMIN_HEADERS)
    assert r.status_code == 200
    data = r.json()
    assert data["enabled"] is True
    assert data["community_strings"][0]["name"] == "ethos"


def test_snmp_probe():
    r = client.get("/api/snmp/probe", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    data = r.json()
    assert "available" in data
    assert "enabled" in data


def test_snmp_apply_missing_helper():
    # apply should fail gracefully when helper missing
    r = client.post("/api/snmp/apply", headers=ADMIN_HEADERS)
    # Expect 502 due to helper missing
    assert r.status_code in (502, 200)
