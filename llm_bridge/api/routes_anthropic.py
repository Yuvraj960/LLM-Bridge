"""Anthropic-compatible Messages API route: POST /v1/messages."""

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
from llm_bridge.api.translators.anthropic_fmt import (
    anthropic_to_chat_request,
    format_anthropic_message,
    stream_anthropic_sse,
)
from llm_bridge.core.errors import GatewayError
from llm_bridge.gateway import Gateway

router = APIRouter(dependencies=[Depends(require_gateway_auth)])


@router.post("/v1/messages")
async def create_message(request: Request, gw: Gateway = Depends(get_gateway)) -> Any:
    started = time.monotonic()
    try:
        body = await request.json()
    except Exception as exc:
        raise GatewayError("Request body must be valid JSON", 400, "invalid_json") from exc
    if not isinstance(body, dict):
        raise GatewayError("Request body must be a JSON object", 400, "invalid_json")
    try:
        chat_req = anthropic_to_chat_request(body)
    except ValueError as exc:
        raise GatewayError(str(exc), 400, "invalid_request") from exc

    model_hdr, chain_hdr, allow_fb = routing_headers(request)
    requested_label = model_hdr or chat_req.model
    try:
        _, result = await gw.route_and_execute(
            chat_req,
            force_auto=False,
            model_header=model_hdr,
            chain_header=chain_hdr,
            allow_fallback=allow_fb,
        )
    except GatewayError as exc:
        await gw.store.log_request(
            endpoint="/v1/messages",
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
                endpoint="/v1/messages",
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
            stream_anthropic_sse(result, on_done=_log_stream),
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    await gw.store.log_request(
        endpoint="/v1/messages",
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
    return JSONResponse(content=format_anthropic_message(result), headers=headers)
