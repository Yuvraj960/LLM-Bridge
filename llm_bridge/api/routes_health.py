"""Health and gateway status endpoints."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends

from llm_bridge import __version__
from llm_bridge.api.deps import get_gateway
from llm_bridge.gateway import Gateway

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "version": __version__, "timestamp": int(time.time())}


@router.get("/v1/status")
async def status(gw: Gateway = Depends(get_gateway)) -> dict[str, Any]:
    summary = await gw.status_summary()
    return {"status": "ok", "version": __version__, **summary}
