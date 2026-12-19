"""EthOS NAS — Audit Log API (security events).

Mounted at ``/api/audit``. Admin-only: the trail can contain every user's
login attempts and file deletions, so a plain account never sees it.

- GET /            list events (filters: user, action, q; limit/offset paging)

Writes happen inside the services (auth, files, sharing) through
``backend.services.audit_service`` — there is no public "record" endpoint on
purpose: an audit trail a client can forge or erase is not a trail.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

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
