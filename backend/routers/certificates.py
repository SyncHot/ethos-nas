"""EthOS NAS — Certificate Manager API.

Endpoints:
- GET  /api/certificates
- GET  /api/certificates/{id}
- POST /api/certificates/import
- POST /api/certificates/acme/request
- POST /api/certificates/{id}/bind
- GET  /api/certificates/expiring
"""

import logging
import time
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from backend.config import settings
from backend.routers.auth import require_admin
from backend.services import cert_manager_service

logger = logging.getLogger("ethos-nas.routers.certificates")
router = APIRouter()


class ACMERequest(BaseModel):
    domain: str
    service: str = "core-ui"


class BindRequest(BaseModel):
    service: str
    cert_id: str


@router.get("/api/certificates")
async def list_certificates(_: Any = Depends(require_admin)) -> List[Dict[str, Any]]:
    return cert_manager_service.list_certs()


@router.get("/api/certificates/{cert_id}")
async def get_certificate(cert_id: str, _: Any = Depends(require_admin)) -> Dict[str, Any]:
    cert = cert_manager_service.get_cert(cert_id)
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return cert


@router.post("/api/certificates/import")
async def import_certificate(
    file: UploadFile = File(...),
    service: str = "",
    domain: str = "",
    _: Any = Depends(require_admin),
):
    # save upload to temp
    temp_path = settings.DATA_DIR / "certs" / f"upload_{int(time.time())}_{file.filename}"
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    content = await file.read()
    temp_path.write_bytes(content)
    try:
        entry = cert_manager_service.import_cert(Path(temp_path), service=service, domain=domain)
    except Exception as exc:
        logger.error("Import failed", exc_info=True)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"id": entry["id"], "names": entry["names"], "days_left": entry["days_left"]}


@router.post("/api/certificates/acme/request")
async def request_acme(req: ACMERequest, _: Any = Depends(require_admin)):
    entry = cert_manager_service.request_acme(req.domain, req.service)
    return entry


@router.post("/api/certificates/{cert_id}/bind")
async def bind_certificate(cert_id: str, req: BindRequest, _: Any = Depends(require_admin)):
    if cert_id != req.cert_id:
        raise HTTPException(status_code=400, detail="cert_id mismatch")
    try:
        cert_manager_service.bind_cert(req.service, cert_id)
    except Exception as exc:
        logger.error("Bind failed", exc_info=True)
        raise HTTPException(status_code=400, detail=str(exc))
    return {"service": req.service, "cert_id": cert_id}


@router.get("/api/certificates/expiring")
async def expiring_certificates(threshold: int = 30, _: Any = Depends(require_admin)):
    return cert_manager_service.check_expiring(threshold)


@router.get("/api/certificates/bindings")
async def list_bindings(_: Any = Depends(require_admin)):
    return cert_manager_service._STORE.get("bindings", {})