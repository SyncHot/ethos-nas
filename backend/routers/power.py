"""EthOS NAS — Power schedule / Wake-on-LAN API (#180).

Mounted at ``/api/power``. Admin-only: power entries can wake machines on
the network, so a plain account never sees or manages them.

- GET    /entries            list persisted entries
- POST   /entries            create an entry (201)
- PATCH  /entries/{id}       update name/mac/ip/schedule/enabled
- DELETE /entries/{id}       remove an entry
- POST   /entries/{id}/send  send the WoL magic packet now

The send endpoint follows the probe semantics of ``docs/api-conventions.md``
("negative results are not errors"): a completed attempt that could not be
delivered answers ``200 {ok: false, detail}`` — the request itself was
processed. Only malformed input or an unknown id is non-2xx.

Persistence lives in ``backend.services.power_schedule_service`` (versioned
json_store); outcomes are reported through the notification center via
``emit_event`` — no bespoke toast anywhere.
"""

import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import power_schedule_service as svc

logger = logging.getLogger("ethos-nas.routers.power")

router = APIRouter(dependencies=[Depends(require_admin)])


class PowerEntryRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    mac: str = Field(min_length=1, max_length=29)
    ip: str = Field(default="", max_length=45)
    schedule: str = Field(default="", max_length=5)
    weekly_plan: List[dict] = Field(default_factory=list)
    exceptions: List[str] = Field(default_factory=list)
    enabled: bool = True


def _http_error(exc: ValueError) -> HTTPException:
    """Map a service ``ValueError`` to the api-conventions error contract."""
    message = str(exc)
    status = 404 if message.startswith("Unknown power entry") else 400
    return HTTPException(status_code=status, detail=message)


@router.get("/entries")
def list_entries() -> dict:
    """All power entries (admin only)."""
    try:
        entries = svc.list_entries()
        return {"items": entries, "total": len(entries)}
    except Exception:  # noqa: BLE001 — surface a real error, never a fake 200
        logger.error("Failed to list power entries", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not load the power entries") from None


@router.post("/entries", status_code=201)
def create_entry(payload: PowerEntryRequest) -> dict:
    """Create a power entry. MAC/IP/schedule are validated by the service."""
    try:
        entry = svc.create_entry(payload.model_dump())
        return entry
    except ValueError as exc:
        raise _http_error(exc) from None
    except Exception:  # noqa: BLE001
        logger.error("Failed to create power entry", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not save the power entry") from None


@router.patch("/entries/{entry_id}")
def update_entry(entry_id: str, payload: PowerEntryRequest) -> dict:
    """Replace the mutable fields of an entry."""
    try:
        entry = svc.update_entry(entry_id, payload.model_dump())
    except ValueError as exc:
        raise _http_error(exc) from None
    except Exception:  # noqa: BLE001
        logger.error("Failed to update power entry %s", entry_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not save the power entry") from None
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Unknown power entry: {entry_id}")
    return entry


@router.delete("/entries/{entry_id}")
def delete_entry(entry_id: str) -> dict:
    """Remove an entry."""
    try:
        removed = svc.delete_entry(entry_id)
    except Exception:  # noqa: BLE001
        logger.error("Failed to delete power entry %s", entry_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not delete the power entry") from None
    if not removed:
        raise HTTPException(status_code=404, detail=f"Unknown power entry: {entry_id}")
    return {"ok": True}


@router.post("/entries/{entry_id}/send")
def send_now(entry_id: str) -> dict:
    """Send the Wake-on-LAN magic packet now (probe semantics: 200 + ok flag)."""
    try:
        result = svc.send_now(entry_id)
    except Exception:  # noqa: BLE001
        logger.error("Failed to send WoL for entry %s", entry_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not send the wake packet") from None
    if result is None:
        raise HTTPException(status_code=404, detail=f"Unknown power entry: {entry_id}")
    ok, detail = result
    return {"ok": ok, "detail": detail}
