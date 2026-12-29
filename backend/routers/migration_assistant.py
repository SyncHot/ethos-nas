"""Migration Assistant router.

Endpoints for Synology/QNAP migration wizard.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services.migration_assistant_service import dry_run, generate_report, verify_shares

logger = logging.getLogger("ethos-nas.routers.migration_assistant")
router = APIRouter()


class DryRunRequest(BaseModel):
    source_path: Optional[str] = None
    model_config = {"extra": "forbid"}


class MigrationReport(BaseModel):
    source: str
    shares_count: int
    users_count: int
    shares: list
    users: list
    dry_run: bool


@router.get("/status")
async def api_status() -> dict:
    return {"service": "migration_assistant", "ready": True}


@router.post("/dry-run")
async def api_dry_run(req: DryRunRequest, _=Depends(require_admin)) -> dict:
    try:
        result = dry_run(req.source_path)
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception:
        logger.error("Dry-run failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Dry-run failed")


@router.post("/report")
async def api_report(req: DryRunRequest, _=Depends(require_admin)) -> dict:
    try:
        report = generate_report(req.source_path)
        return report
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception:
        logger.error("Report generation failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Report generation failed")


@router.post("/verify")
async def api_verify(req: DryRunRequest, _=Depends(require_admin)) -> dict:
    try:
        v = verify_shares(req.source_path)
        return v
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception:
        logger.error("Verification failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Verification failed")