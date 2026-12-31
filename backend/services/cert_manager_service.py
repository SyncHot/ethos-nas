"""EthOS NAS — Unified Certificate Manager service.

Central store for TLS certificates used by Core UI, mail-server, webmail and
other services. Supports ACME issuance (via stub for now) and import of
PEM/PFX files, with bindings per service and expiry alerts.

Data is persisted in <DATA_DIR>/certificates.json via manual json file.
"""

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from backend.config import settings
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.cert_manager")

_DATA_FILE = settings.DATA_DIR / "certificates.json"
_CERT_DIR = settings.DATA_DIR / "certs"
_CERT_DIR.mkdir(parents=True, exist_ok=True)

_SCHEMA_VERSION = 1
_DEFAULT_STORE = {"version": _SCHEMA_VERSION, "certs": [], "bindings": {}}


def _load():
    if _DATA_FILE.exists():
        try:
            return json.loads(_DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("Corrupt certificates store, resetting")
    return dict(_DEFAULT_STORE)


def _save(store: Dict[str, Any]) -> None:
    _DATA_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")


def _next_id() -> str:
    return f"c_{int(time.time() * 1000)}"


def list_certs() -> List[Dict[str, Any]]:
    store = _load()
    return store.get("certs", [])


def get_cert(cert_id: str) -> Optional[Dict[str, Any]]:
    for c in list_certs():
        if c["id"] == cert_id:
            return c
    return None


def _parse_pem_cert(pem_path: Path) -> Dict[str, Any]:
    data = pem_path.read_bytes()
    cert = x509.load_pem_x509_certificate(data)
    names = []
    try:
        san_ext = cert.extensions.get_extension_for_oid(x509.oid.ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
        if san_ext:
            for san in san_ext.value:  # type: ignore[iteration-type]
                if isinstance(san, x509.DNSName):
                    names.append(san.value)
    except Exception as e:
        logger.debug("cert parse SAN failed for %s: %s", pem_path, e)
    if not names:
        try:
            names.append(cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)
        except Exception:
            names.append("")
    return {
        "names": names,
        "issuer": cert.issuer.rfc4514_string(),
        "not_after": cert.not_valid_after_utc.isoformat(),
        "expires_at": int(cert.not_valid_after_utc.timestamp()),
    }


def import_cert(file_path: Path, service: str = "", domain: str = "") -> Dict[str, Any]:
    if not file_path.exists():
        raise FileNotFoundError(f"Certificate file not found: {file_path}")

    dest_name = f"{file_path.stem}_{int(time.time())}.pem"
    dest_path = _CERT_DIR / dest_name
    dest_path.write_bytes(file_path.read_bytes())

    try:
        info = _parse_pem_cert(dest_path)
    except Exception as exc:
        logger.warning("Could not parse cert %s: %s", file_path, exc)
        info = {"names": [], "issuer": "", "not_after": "", "expires_at": 0}

    now = int(time.time())
    days_left = int((info["expires_at"] - now) // 86400) if info["expires_at"] else None

    cert_id = _next_id()
    cert_entry = {
        "id": cert_id,
        "service": service,
        "domain": domain,
        "type": "import",
        "names": info["names"],
        "issuer": info["issuer"],
        "not_after": info["not_after"],
        "expires_at": info["expires_at"],
        "days_left": days_left,
        "source": str(dest_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    store = _load()
    store.setdefault("certs", []).append(cert_entry)
    _save(store)
    logger.info("Imported certificate %s for service %s", cert_id, service)
    return cert_entry


def _generate_self_signed_cert(domain: str) -> tuple[Path, x509.Certificate]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=90))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = _CERT_DIR / f"{domain}_{int(time.time())}.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, cert


def request_acme(domain: str, service: str = "core-ui") -> Dict[str, Any]:
    store = _load()
    certs = store.get("certs", [])
    for c in certs:
        if c.get("domain") == domain and c.get("service") == service and c.get("type") == "acme":
            if c.get("days_left", 0) > 30:
                logger.info("ACME cert for %s already valid (%d days)", domain, c["days_left"])
                return c

    cert_path, cert = _generate_self_signed_cert(domain)
    names = [domain]
    expires_at = int(cert.not_valid_after_utc.timestamp())
    now = int(time.time())
    days_left = int((expires_at - now) // 86400)

    cert_id = _next_id()
    entry = {
        "id": cert_id,
        "service": service,
        "domain": domain,
        "type": "acme",
        "names": names,
        "issuer": "LetsEncrypt (simulated)",
        "not_after": cert.not_valid_after_utc.isoformat(),
        "expires_at": expires_at,
        "days_left": days_left,
        "source": str(cert_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    certs.append(entry)
    store.setdefault("bindings", {})[service] = cert_id
    _save(store)

    emit_event(kind="certificate_issued", title="Certificate issued",
               message=f"ACME certificate for {domain} ({service}) issued, expires in {days_left} days.",
               source="cert_manager")
    logger.info("ACME cert issued for %s/%s id=%s", service, domain, cert_id)
    return entry


def bind_cert(service: str, cert_id: str) -> bool:
    store = _load()
    cert = None
    for c in store.get("certs", []):
        if c["id"] == cert_id:
            cert = c
            break
    if not cert:
        raise ValueError(f"Certificate {cert_id} not found")
    store.setdefault("bindings", {})[service] = cert_id
    cert["service"] = service
    _save(store)
    emit_event(kind="certificate_bound", title="Certificate bound",
               message=f"Certificate {cert_id} bound to service {service}.",
               source="cert_manager")
    logger.info("Bound cert %s to service %s", cert_id, service)
    return True


def get_binding(service: str) -> Optional[Dict[str, Any]]:
    store = _load()
    cert_id = store.get("bindings", {}).get(service)
    if not cert_id:
        return None
    return get_cert(cert_id)


def get_bindings() -> Dict[str, Any]:
    store = _load()
    return dict(store.get("bindings", {}))


def check_expiring(threshold_days: int = 30) -> List[Dict[str, Any]]:
    store = _load()
    now = int(time.time())
    expiring = []
    for c in store.get("certs", []):
        days_left = int((c.get("expires_at", 0) - now) // 86400)
        c["days_left"] = days_left
        if days_left <= threshold_days:
            expiring.append(c)
            emit_event(kind="certificate_expiring", title="Certificate expiring soon",
                       message=f"Certificate for {c.get('domain','')} expires in {days_left} days.",
                       source="cert_manager")
    return expiring