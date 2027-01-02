"""Behavioral tests for unified certificate manager."""

import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

from backend.config import settings
from backend.services import cert_manager_service


@pytest.fixture
def isolated_store():
    tmp_dir = Path(tempfile.mkdtemp())
    original_data_dir = settings.DATA_DIR
    settings.DATA_DIR = tmp_dir
    cert_manager_service._DATA_FILE = tmp_dir / "certificates.json"
    cert_manager_service._CERT_DIR = tmp_dir / "certs"
    cert_manager_service._CERT_DIR.mkdir(parents=True, exist_ok=True)
    yield tmp_dir
    settings.DATA_DIR = original_data_dir


def test_list_empty(isolated_store):
    certs = cert_manager_service.list_certs()
    assert certs == []


def test_acme_request_creates_cert(isolated_store):
    entry = cert_manager_service.request_acme("example.com", "core-ui")
    assert entry["domain"] == "example.com"
    assert entry["service"] == "core-ui"
    assert entry["type"] == "acme"
    assert cert_manager_service.get_cert(entry["id"]) is not None


def test_bind_cert(isolated_store):
    entry = cert_manager_service.request_acme("example.com", "core-ui")
    ok = cert_manager_service.bind_cert("mail-server", entry["id"])
    assert ok is True
    bound = cert_manager_service.get_binding("mail-server")
    assert bound is not None and bound["id"] == entry["id"]


def test_import_cert(isolated_store):
    tmp_dir = Path(tempfile.mkdtemp())
    pem_path = tmp_dir / "dummy.pem"
    pem_path.write_bytes(b"dummy")
    import_entry = cert_manager_service.import_cert(pem_path, service="webmail", domain="webmail.example.com")
    assert import_entry["service"] == "webmail"
    assert import_entry["type"] == "import"
    assert Path(import_entry["source"]).exists()


def test_expiring_detection(isolated_store):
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
    assert any(c["id"] == "c_test" for c in expiring)


def test_corrupt_file_recovery(isolated_store):
    # Create a cert so file exists
    entry = cert_manager_service.request_acme("example.com", "core-ui")
    assert cert_manager_service.get_cert(entry["id"]) is not None

    data_file = cert_manager_service._DATA_FILE
    assert data_file.exists()

    # Corrupt the JSON file
    data_file.write_text("THIS IS NOT JSON { broken")

    # Loading should recover to default (empty list) and quarantine the file
    certs = cert_manager_service.list_certs()
    assert certs == [], "Corrupt store should be reset to empty default"

    # The original file should have been quarantined
    remaining = list(data_file.parent.glob(f"{data_file.stem}.corrupt-*{data_file.suffix}"))
    assert len(remaining) >= 1, "Corrupt file should be quarantined"
    # After quarantine, loading again returns default without error
    certs2 = cert_manager_service.list_certs()
    assert certs2 == []
