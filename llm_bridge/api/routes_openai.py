"""OpenAI-compatible routes: /v1/models, /v1/chat/completions, /v1/auto/chat/completions."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from llm_bridge.api.deps import (
    diagnostic_headers,
    get_gateway,
    require_gateway_auth,
    routing_headers,
)
from llm_bridge.api.translators.openai_fmt import format_completion, stream_sse
from llm_bridge.core.errors import GatewayError
from llm_bridge.core.models import ChatRequest
from llm_bridge.gateway import Gateway

router = APIRouter(dependencies=[Depends(require_gateway_auth)])


@router.get("/v1/models")
async def list_models(gw: Gateway = Depends(get_gateway)) -> dict[str, Any]:
    created = int(gw.started_at)
    items = await gw.catalog.list_models(only_usable=False)
    return {
        "object": "list",
        "data": [
            {
                "id": m["id"],
                "object": "model",
                "created": created,
                "owned_by": m["provider"],
                "llm_bridge": {k: v for k, v in m.items() if k != "id"},
            }
            for m in items
        ],
    }


async def _handle_chat(request: Request, gw: Gateway, *, force_auto: bool, endpoint: str) -> Any:
    started = time.monotonic()
    try:
        body = await request.json()
    except Exception as exc:
        raise GatewayError("Request body must be valid JSON", 400, "invalid_json") from exc
    if not isinstance(body, dict):
        raise GatewayError("Request body must be a JSON object", 400, "invalid_json")
    try:
        chat_req = ChatRequest.from_openai(body)
    except ValueError as exc:
        raise GatewayError(str(exc), 400, "invalid_request") from exc

    model_hdr, chain_hdr, allow_fb = routing_headers(request)
    requested_label = "auto" if force_auto else (model_hdr or chat_req.model)
    try:
        _, result = await gw.route_and_execute(
            chat_req,
            force_auto=force_auto,
            model_header=model_hdr,
            chain_header=chain_hdr,
            allow_fallback=allow_fb,
        )
    except GatewayError as exc:
        await gw.store.log_request(
            endpoint=endpoint,
            requested_model=requested_label,
            attempts=exc.attempts,
            stream=chat_req.stream,
            latency_ms=int((time.monotonic() - started) * 1000),
            status_code=exc.status,
            error=exc.message[:400],
        )
        raise

    headers = diagnostic_headers(result)
    if chat_req.stream:
        async def _log_stream() -> None:
            await gw.store.log_request(
                endpoint=endpoint,
                requested_model=requested_label,
                resolved_target=result.target.id,
                fallback_used=result.fallback_used,
                attempts=result.attempts_dicts,
                stream=True,
                latency_ms=int((time.monotonic() - started) * 1000),
                status_code=200,
                prompt_tokens=result.usage.prompt_tokens,
                completion_tokens=result.usage.completion_tokens,
                error=result.stream_error,
            )

        return StreamingResponse(
            stream_sse(result, include_usage=chat_req.include_usage, on_done=_log_stream),
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    await gw.store.log_request(
        endpoint=endpoint,
        requested_model=requested_label,
        resolved_target=result.target.id,
        fallback_used=result.fallback_used,
        attempts=result.attempts_dicts,
        stream=False,
        latency_ms=int((time.monotonic() - started) * 1000),
        status_code=200,
        prompt_tokens=result.usage.prompt_tokens,
        completion_tokens=result.usage.completion_tokens,
    )
    return JSONResponse(content=format_completion(result), headers=headers)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, gw: Gateway = Depends(get_gateway)) -> Any:
    return await _handle_chat(request, gw, force_auto=False, endpoint="/v1/chat/completions")


@router.post("/v1/auto/chat/completions")
async def auto_chat_completions(request: Request, gw: Gateway = Depends(get_gateway)) -> Any:
    return await _handle_chat(request, gw, force_auto=True, endpoint="/v1/auto/chat/completions")
