"""Site-to-site VPN wizard API.

Provides endpoints for pairing two EthOS NAS devices via WireGuard site-to-site.
"""

import logging
from fastapi import APIRouter, HTTPException, Depends

logger = logging.getLogger("ethos-nas.routers.s2s_vpn")
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services.s2s_vpn_service import (
    create_pair,
    get_pair,
    list_pairs,
    verify_pair,
)

router = APIRouter(prefix="/api/s2s-vpn", tags=["s2s-vpn"], dependencies=[Depends(require_admin)])


class PairCreate(BaseModel):
    name: str
    remote_host: str
    remote_pubkey: str


class PairResponse(BaseModel):
    id: str
    name: str
    remote_host: str
    status: str


@router.get("/pairs")
def api_list_pairs():
    pairs = list_pairs()
    return {"pairs": pairs}


@router.post("/pairs")
def api_create_pair(payload: PairCreate):
    if not payload.name or not payload.remote_host or not payload.remote_pubkey:
        raise HTTPException(status_code=400, detail="name, remote_host and remote_pubkey are required")
    pair = create_pair(payload.name, payload.remote_host, payload.remote_pubkey)
    return {"pair": pair}


@router.get("/pairs/{pair_id}")
def api_get_pair(pair_id: str):
    pair = get_pair(pair_id)
    if not pair:
        raise HTTPException(status_code=404, detail="Pair not found")
    return {"pair": pair}


@router.post("/pairs/{pair_id}/verify")
def api_verify_pair(pair_id: str):
    raise HTTPException(status_code=501, detail="Verification not implemented")


@router.get("/pairs/{pair_id}/qr")
def api_qr_pair(pair_id: str):
    pair = get_pair(pair_id)
    if not pair:
        raise HTTPException(status_code=404, detail="Pair not found")
    from backend.services.s2s_vpn_service import generate_qr_payload

    payload = generate_qr_payload(pair)
    # Generate QR locally to avoid leaking data to external service
    import io
    import qrcode
    import qrcode.image.svg

    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=6, border=2)
    buf = io.BytesIO()
    image.save(buf)
    qr_svg = buf.getvalue().decode("utf-8")
    return {"pair_id": pair_id, "qr_payload": payload, "qr_svg": qr_svg}
