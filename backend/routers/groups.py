"""Admin Linux group management (#183): list, create/delete and membership.

Spec: docs/user-management.md. Every route is admin-only. Groups are real
Linux groups (``/etc/group``); every privileged step goes through the same
root-owned helper as the account lifecycle (``services/user_accounts.py`` →
``deploy/ethos-user-accounts``, argument-free sudo rule). The helper refuses
reserved/system groups and gids < 1000 for mutation; this router adds no
policy of its own beyond authZ.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import user_accounts

logger = logging.getLogger("ethos-nas.routers.groups")
router = APIRouter()


class CreateGroupRequest(BaseModel):
    name: str
    model_config = {"extra": "forbid"}


class GroupMemberRequest(BaseModel):
    username: str
    model_config = {"extra": "forbid"}


def _actor(request: Request) -> str:
    user = getattr(request.state, "current_user", None) or {}
    return str(user.get("username") or "")


def _http_error(exc: Exception, action: str) -> HTTPException:
    if isinstance(exc, user_accounts.UserAccountNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, user_accounts.UserAccountConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, user_accounts.UserPolicyError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, user_accounts.UserAccountUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    logger.error("Group operation %s failed", action, exc_info=True)
    return HTTPException(status_code=500, detail="Group operation failed")


@router.get("")
async def list_groups(_admin: dict = Depends(require_admin)) -> dict:
    """All Linux groups with members and a `manageable` flag."""
    try:
        return user_accounts.list_groups()
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc, "list") from None


@router.post("", status_code=201)
async def create_group(req: CreateGroupRequest, request: Request,
                       _admin: dict = Depends(require_admin)) -> dict:
    """Create a Linux group (gid >= 1000 via the helper)."""
    try:
        return user_accounts.create_group(req.name, actor=_actor(request))
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc, "create") from None


@router.delete("/{name}")
async def delete_group(name: str, request: Request,
                       _admin: dict = Depends(require_admin)) -> dict:
    """Delete a group; the helper refuses primary/system groups."""
    try:
        return user_accounts.delete_group(name, actor=_actor(request))
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc, "delete") from None


@router.post("/{name}/members")
async def add_member(name: str, req: GroupMemberRequest, request: Request,
                     _admin: dict = Depends(require_admin)) -> dict:
    """Add an existing account to a manageable group (usermod -aG)."""
    try:
        return user_accounts.add_user_to_group(req.username, name, actor=_actor(request))
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc, "add-member") from None


@router.delete("/{name}/members/{username}")
async def remove_member(name: str, username: str, request: Request,
                        _admin: dict = Depends(require_admin)) -> dict:
    """Remove an account from a group (gpasswd -d)."""
    try:
        return user_accounts.remove_user_from_group(username, name, actor=_actor(request))
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc, "remove-member") from None
