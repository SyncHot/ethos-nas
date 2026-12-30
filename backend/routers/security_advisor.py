"""EthOS NAS — Security Advisor API."""

import logging
from fastapi import APIRouter, HTTPException, Depends

logger = logging.getLogger("ethos-nas.routers.security_advisor")
from typing import Any

from backend.config import settings
from backend.services import security_advisor_service
from backend.routers.auth import require_admin

router = APIRouter()


@router.get("/security/advisor/checks")
async def advisor_checks(user=Depends(require_admin)) -> dict[str, Any]:
    data = security_advisor_service.get_checks()
    return data


@router.post("/security/advisor/rescan")
async def advisor_rescan(user=Depends(require_admin)) -> dict[str, Any]:
    data = security_advisor_service.run_scan()
    total_weight = sum(d["weight"] for d in security_advisor_service.CHECK_DEFS)
    passed_weight = sum(
        data["checks"][d["id"]]["weight"]
        for d in security_advisor_service.CHECK_DEFS
        if data["checks"].get(d["id"], {}).get("passed")
    )
    score = round(passed_weight / total_weight * 100) if total_weight else 0
    return {"last_scan": data.get("last_scan"), "score": score}


@router.post("/security/advisor/checks/{check_id}/fix")
async def advisor_fix(check_id: str, user=Depends(require_admin)) -> dict[str, Any]:
    if check_id not in {d["id"] for d in security_advisor_service.CHECK_DEFS}:
        raise HTTPException(status_code=404, detail="Check not found")
    res = security_advisor_service.apply_fix(check_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("message", "Fix failed"))
    # Re-run scan to update status
    security_advisor_service.run_scan()
    return {"ok": True, "message": res.get("message")}


@router.get("/security/advisor/report")
async def advisor_report(user=Depends(require_admin)) -> dict[str, Any]:
    report = security_advisor_service.export_report()
    return {"report": report}


@router.get("/security/advisor/score")
async def advisor_score(user=Depends(require_admin)) -> dict[str, Any]:
    data = security_advisor_service.get_checks()
    return {"score": data["score"], "last_scan": data["last_scan"]}