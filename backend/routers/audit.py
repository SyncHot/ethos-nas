"""EthOS NAS — Audit Log API (security events).

Mounted at ``/api/audit``. Admin-only: the trail can contain every user's
login attempts and file deletions, so a plain account never sees it.

- GET /            list events (filters: user, action, q; limit/offset paging)
- GET /export      export CSV/JSON with filters
- GET /config      get audit config
- POST /config     update audit config
- GET /verify      verify hash chain integrity

Writes happen inside the services (auth, files, sharing) through
``backend.services.audit_service`` — there is no public "record" endpoint on
purpose: an audit trail a client can forge or erase is not a trail.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from backend.routers.auth import require_admin
from backend.services import audit_service

logger = logging.getLogger("ethos-nas.routers.audit")

router = APIRouter(dependencies=[Depends(require_admin)])


@router.get("")
def list_audit(
    user: str = Query(default="", max_length=64),
    action: str = Query(default="", max_length=64),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=500, ge=0, le=5000),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """Filtered audit listing, newest first (admin only)."""
    try:
        return audit_service.list_events(
            user=user or None,
            action=action or None,
            q=q or None,
            limit=limit,
            offset=offset,
        )
    except Exception:  # noqa: BLE001 — surface a real error, never a fake 200
        logger.error("Failed to list audit events", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not load the audit log") from None


@router.get("/export")
def export_audit(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    user: str = Query(default="", max_length=64),
    action: str = Query(default="", max_length=64),
    q: str = Query(default="", max_length=200),
):
    """Export audit events as CSV or JSON."""
    try:
        if format == "csv":
            csv_data = audit_service.export_csv(
                user=user or None,
                action=action or None,
                q=q or None,
                limit=0,
            )
            return Response(content=csv_data, media_type="text/csv", headers={
                "Content-Disposition": "attachment; filename=audit_export.csv"
            })
        else:
            events = audit_service.export_events(
                user=user or None,
                action=action or None,
                q=q or None,
                limit=0,
            )
            import json
            return Response(content=json.dumps(events, separators=(",", ":")), media_type="application/json", headers={
                "Content-Disposition": "attachment; filename=audit_export.json"
            })
    except Exception:
        logger.error("Failed to export audit events", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not export audit log") from None


@router.get("/config")
def get_audit_config():
    """Get audit configuration."""
    try:
        return audit_service.get_config()
    except Exception:
        logger.error("Failed to get audit config", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not load audit config") from None


@router.post("/config")
def update_audit_config(cfg: dict):
    """Update audit configuration (retention, forwarding, hash chain)."""
    try:
        # Validate keys
        allowed = {"retention_days", "archive_path", "forwarding_enabled", "syslog_host", "syslog_port", "syslog_transport", "webhook_url", "webhook_headers", "hash_chain_enabled"}
        if not set(cfg).issubset(allowed):
            raise HTTPException(status_code=400, detail="Invalid config keys")
        current = audit_service.get_config()
        current.update(cfg)
        audit_service.set_config(current)
        return {"status": "ok", "config": current}
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to update audit config", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not update audit config") from None


@router.get("/verify")
def verify_audit_chain():
    """Verify hash chain integrity."""
    try:
        return audit_service.verify_hash_chain()
    except Exception:
        logger.error("Failed to verify audit chain", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not verify audit chain") from None