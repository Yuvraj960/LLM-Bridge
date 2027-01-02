"""FastAPI dependencies for gateway auth, routing headers and diagnostic response headers."""

from __future__ import annotations

from fastapi import Depends, Request

from llm_bridge.adapters.registry import WEB_PROVIDERS
from llm_bridge.core.disclaimers import CONTEXT_WARNING, CONTEXT_WARNING_HEADER
from llm_bridge.core.errors import GatewayError
from llm_bridge.gateway import Gateway
from llm_bridge.router.fallback import EngineResult


def get_gateway(request: Request) -> Gateway:
    return request.app.state.gateway


def _extract_api_key(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    xkey = request.headers.get("x-api-key")
    return xkey.strip() if xkey and xkey.strip() else None


async def require_gateway_auth(request: Request, gw: Gateway = Depends(get_gateway)) -> None:
    """Enforce virtual gateway keys unless local zero-auth mode applies (ADR-008)."""
    require_key = bool(await gw.store.get_setting("require_gateway_key"))
    has_keys = await gw.store.count_gateway_keys() > 0
    if not require_key and not has_keys:
        return
    token = _extract_api_key(request)
    if not token:
        raise GatewayError(
            "Missing API key. Pass 'Authorization: Bearer sk-bridge-...' or 'x-api-key'.",
            401,
            "missing_api_key",
        )
    if await gw.store.verify_gateway_key(token) is None:
        raise GatewayError("Invalid or disabled gateway API key.", 401, "invalid_api_key")


def routing_headers(request: Request) -> tuple[str | None, str | None, bool | None]:
    """Read optional X-LLM-Model, X-Fallback-Chain and X-Allow-Fallback headers."""
    model_hdr = (request.headers.get("x-llm-model") or "").strip() or None
    chain_hdr = (request.headers.get("x-fallback-chain") or "").strip() or None
    allow_raw = (request.headers.get("x-allow-fallback") or "").strip().lower()
    if allow_raw in ("1", "true", "yes", "on"):
        allow_fb: bool | None = True
    elif allow_raw in ("0", "false", "no", "off"):
        allow_fb = False
    else:
        allow_fb = None
    return model_hdr, chain_hdr, allow_fb


def diagnostic_headers(result: EngineResult) -> dict[str, str]:
    headers = {
        "X-LLM-Bridge-Provider": result.target.provider,
        "X-LLM-Bridge-Model": result.target.id,
        "X-LLM-Bridge-Fallback-Used": "true" if result.fallback_used else "false",
        "X-LLM-Bridge-Fallback-Attempts": str(len(result.attempts)),
    }
    if result.resolution.substituted:
        headers["X-LLM-Bridge-Model-Substituted"] = "true"
    if result.fallback_used or result.resolution.substituted or result.target.provider in WEB_PROVIDERS:
        headers[CONTEXT_WARNING_HEADER] = CONTEXT_WARNING
    return headers
