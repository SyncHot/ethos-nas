#!/usr/bin/env python3
"""Simple test script for unified certificate manager.

Run: .venv/bin/python tests/test_cert_manager.py
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.config import settings
from backend.services import cert_manager_service

tmp_dir = Path(tempfile.mkdtemp())
original_data_dir = settings.DATA_DIR
settings.DATA_DIR = tmp_dir
cert_manager_service._DATA_FILE = tmp_dir / "certificates.json"
cert_manager_service._CERT_DIR = tmp_dir / "certs"
cert_manager_service._CERT_DIR.mkdir(parents=True, exist_ok=True)


def check(name, cond):
    if cond:
        print(f"PASS: {name}")
    else:
        print(f"FAIL: {name}")
        sys.exit(1)


print("Testing cert manager...")

certs = cert_manager_service.list_certs()
check("list empty", certs == [])

entry = cert_manager_service.request_acme("example.com", "core-ui")
check(
    "request acme creates cert",
    entry["domain"] == "example.com" and entry["service"] == "core-ui" and entry["type"] == "acme",
)
check("cert retrieved", cert_manager_service.get_cert(entry["id"]) is not None)

ok = cert_manager_service.bind_cert("mail-server", entry["id"])
check("bind cert", ok is True)
bound = cert_manager_service.get_binding("mail-server")
check("binding retrieved", bound is not None and bound["id"] == entry["id"])

pem_path = tmp_dir / "dummy.pem"
pem_path.write_bytes(b"dummy")
import_entry = cert_manager_service.import_cert(pem_path, service="webmail", domain="webmail.example.com")
check("import cert", import_entry["service"] == "webmail" and import_entry["type"] == "import")
check("import file exists", Path(import_entry["source"]).exists())

# expiry check
from datetime import datetime, timezone, timedelta

# create a cert with short expiry by directly appending
store_path = tmp_dir / "certificates.json"
import json

store = cert_manager_service._load()
short_entry = {
    "id": "c_test",
    "service": "core-ui",
    "domain": "test.local",
    "type": "acme",
    "names": ["test.local"],
    "issuer": "test",
    "not_after": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
    "expires_at": int((datetime.now(timezone.utc) + timedelta(days=5)).timestamp()),
    "days_left": 5,
    "source": "",
    "created_at": datetime.now(timezone.utc).isoformat(),
}
store.setdefault("certs", []).append(short_entry)
cert_manager_service._save(store)

expiring = cert_manager_service.check_expiring(threshold_days=10)
check("expiring detection", any(c["id"] == "c_test" for c in expiring))

print("All checks passed.")
sys.exit(0)
