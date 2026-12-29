#!/usr/bin/env python3
"""Test audit export, forwarding config, retention, hash chain."""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "audit-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-audit-export-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config
config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient
from backend.main import app
from backend.services import audit_service

client = TestClient(app, raise_server_exceptions=False)

def _token():
    import base64, hashlib, hmac, json, time
    def enc(d): return base64.urlsafe_b64encode(d).decode().rstrip("=")
    header = enc(json.dumps({"alg":"HS256","typ":"JWT"}).encode())
    payload = enc(json.dumps({"sub":"admin","username":"admin","role":"admin","exp":int(time.time())+3600,"iat":int(time.time())}).encode())
    sig = enc(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"

def auth():
    return {"Authorization": f"Bearer {_token()}"}

def main():
    # enable hash chain and forwarding config
    cfg = audit_service.get_config()
    cfg["hash_chain_enabled"] = True
    cfg["retention_days"] = 1
    audit_service.set_config(cfg)

    # record events
    audit_service.record("login", user="alice", target="session")
    audit_service.record("login_failed", user="bob", target="session")
    audit_service.record("file_delete", user="alice", target="/tmp/file.txt")

    # export json
    r = client.get("/api/audit/export?format=json", headers=auth())
    assert r.status_code == 200, f"export json failed {r.status_code}"
    data = r.json()
    assert isinstance(data, list) and len(data) >= 3, f"export count {len(data)}"
    print("PASS: export json")

    # export csv
    r = client.get("/api/audit/export?format=csv", headers=auth())
    assert r.status_code == 200, f"export csv failed {r.status_code}"
    text = r.text
    assert "id,ts,user,action" in text, "csv header missing"
    assert "login" in text, "csv data missing"
    print("PASS: export csv")

    # verify hash chain
    r = client.get("/api/audit/verify", headers=auth())
    assert r.status_code == 200
    v = r.json()
    assert v.get("ok") is True, f"hash chain not ok {v}"
    print("PASS: hash chain verify")

    # config get/set
    r = client.get("/api/audit/config", headers=auth())
    assert r.status_code == 200
    cfg2 = r.json()
    assert cfg2.get("hash_chain_enabled") is True
    print("PASS: config get")

    r = client.post("/api/audit/config", json={"retention_days": 7}, headers=auth())
    assert r.status_code == 200
    assert r.json()["config"]["retention_days"] == 7
    print("PASS: config update")

    # retention sweep
    audit_service.record("login", user="old", target="session")
    store = audit_service._STORE.load()
    for e in store.get("events", []):
        if e.get("user") == "old":
            e["ts"] = "2020-01-01T00:00:00+00:00"
    audit_service._STORE.save(store)
    removed = audit_service.sweep()
    assert removed >= 1, f"sweep removed {removed}"
    r = client.get("/api/audit?user=old", headers=auth())
    assert r.json().get("total", 0) == 0
    print("PASS: retention sweep")

    # archive file exists
    archive_dir = Path(cfg["archive_path"])
    files = list(archive_dir.glob("audit_archive_*.jsonl"))
    assert len(files) >= 1, "archive file not created"
    print("PASS: archive created")

    print("\nAll checks passed")
    return 0

if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    sys.exit(code)