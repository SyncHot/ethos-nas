"""SFTP management router."""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import sftp_service, audit_service

logger = logging.getLogger("ethos-nas.routers.sftp")
router = APIRouter(dependencies=[Depends(require_admin)])

class SftpUserCreate(BaseModel):
    username: str
    chroot_path: str
    enabled: bool = True

class SftpKeyAdd(BaseModel):
    public_key: str

@router.get("/users")
async def list_sftp_users():
    return sftp_service.list_users()

@router.post("/users")
async def create_sftp_user(body: SftpUserCreate):
    try:
        return sftp_service.create_user(body.username, body.chroot_path, body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.delete("/users/{username}")
async def delete_sftp_user(username: str):
    try:
        return sftp_service.delete_user(username)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/users/{username}/keys")
async def add_key(username: str, body: SftpKeyAdd):
    try:
        return sftp_service.add_key(username, body.public_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.delete("/users/{username}/keys")
async def remove_key(username: str, key: str = Query(...)):
    try:
        return sftp_service.remove_key(username, key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/users/{username}/enable")
async def enable_user(username: str, enabled: bool = True):
    try:
        return sftp_service.set_enabled(username, enabled)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.get("/audit")
async def list_sftp_audit(limit: int = 100):
    try:
        data = audit_service.list_events(q="sftp", limit=limit)
        return data
    except Exception:
        logger.error("Failed to list SFTP audit events", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not load SFTP audit")