"""Health Report router — UI + API for monthly health reports."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

logger = logging.getLogger("ethos-nas.routers.health_report")
from fastapi.responses import FileResponse

from backend.services import health_report_service as hrs

router = APIRouter(prefix="/report", tags=["health-report"])


@router.get("")
def list_reports():
    return {"reports": hrs.list_reports()}


@router.get("/{report_id}")
def get_report(report_id: str):
    rep = hrs.get_report(report_id)
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found")
    return rep


@router.post("/generate")
def generate_report():
    result = hrs.generate_report()
    return {"status": "ok", "report": result}


@router.get("/{report_id}/html")
def download_html(report_id: str):
    rep = hrs.get_report(report_id)
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found")
    return FileResponse(rep["html"], media_type="text/html")


@router.get("/{report_id}/csv")
def download_csv(report_id: str):
    rep = hrs.get_report(report_id)
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found")
    return FileResponse(rep["csv"], media_type="text/csv")


@router.get("/{report_id}/pdf")
def download_pdf(report_id: str):
    rep = hrs.get_report(report_id)
    if not rep:
        raise HTTPException(status_code=404, detail="Report not found")
    return FileResponse(rep["pdf"], media_type="application/pdf")