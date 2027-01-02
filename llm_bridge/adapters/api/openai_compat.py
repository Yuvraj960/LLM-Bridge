"""Universal adapter for any OpenAI-compatible `/chat/completions` endpoint.

Covers OpenRouter, Groq, NVIDIA Build, Google AI Studio (OpenAI-compat), Cerebras, Mistral,
Ollama, LM Studio and custom endpoints. Requests are passed through almost verbatim (ADR-004).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from llm_bridge.adapters.base import BaseAdapter, Credential
from llm_bridge.core.errors import ProviderError, UpstreamError, classify_http
from llm_bridge.core.models import ChatRequest, Chunk, Completion, Usage, estimate_tokens


def _usage(raw: dict[str, Any] | None) -> Usage | None:
    if not raw:
        return None
    return Usage(int(raw.get("prompt_tokens") or 0), int(raw.get("completion_tokens") or 0))


def _inline_error(obj: dict[str, Any]) -> ProviderError:
    """Some providers (e.g. OpenRouter) report errors inside a 200 response/stream."""
    err = obj.get("error") or {}
    if not isinstance(err, dict):
        err = {"message": str(err)}
    code = err.get("code")
    status = int(code) if isinstance(code, int) or (isinstance(code, str) and code.isdigit()) else 502
    return classify_http(status, str(err.get("message") or err))


class OpenAICompatAdapter(BaseAdapter):
    supports_tools = True

    def __init__(self, provider: dict[str, Any], client: httpx.AsyncClient):
        self.provider = provider
        self.client = client
        self.base_url = provider["base_url"].rstrip("/")

    # ------------------------------------------------------------------ helpers
    def _headers(self, cred: Credential | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        headers.update(self.provider.get("extra_headers") or {})
        if cred is not None and cred.kind == "key" and cred.secret:
            headers["Authorization"] = f"Bearer {cred.secret}"
        return headers

    def _payload(self, model: str, req: ChatRequest, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": model, "messages": req.messages, "stream": stream}
        payload.update(req.params)
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def _post(self, cred: Credential, model: str, req: ChatRequest) -> dict[str, Any]:
        try:
            resp = await self.client.post(f"{self.base_url}/chat/completions",
                                          json=self._payload(model, req, False), headers=self._headers(cred))
        except httpx.TimeoutException as exc:
            raise UpstreamError(f"Timeout calling {self.provider['slug']}") from exc
        except httpx.TransportError as exc:
            raise UpstreamError(f"Cannot reach {self.base_url}: {exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            raise classify_http(resp.status_code, resp.text, resp.headers)
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpstreamError("Upstream returned non-JSON response") from exc
        if data.get("error"):
            raise _inline_error(data)
        return data

    # ------------------------------------------------------------------ adapter API
    async def complete(self, cred: Credential, model: str, req: ChatRequest) -> Completion:
        data = await self._post(cred, model, req)
        choices = data.get("choices") or []
        if not choices:
            raise UpstreamError("Upstream returned no choices")
        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        usage = _usage(data.get("usage")) or Usage(
            sum(estimate_tokens(str(m.get("content", ""))) for m in req.messages), estimate_tokens(content))
        return Completion(
            content=content,
            finish_reason=choices[0].get("finish_reason") or "stop",
            usage=usage,
            tool_calls=msg.get("tool_calls") or None,
            reasoning=msg.get("reasoning_content") or msg.get("reasoning") or None,
        )

    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        url = f"{self.base_url}/chat/completions"
        try:
            async with self.client.stream("POST", url, json=self._payload(model, req, True),
                                          headers=self._headers(cred)) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    raise classify_http(resp.status_code, body, resp.headers)
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    if obj.get("error"):
                        raise _inline_error(obj)
                    usage = _usage(obj.get("usage"))
                    choices = obj.get("choices") or []
                    if not choices:
                        if usage:
                            yield Chunk(usage=usage)
                        continue
                    delta = choices[0].get("delta") or {}
                    yield Chunk(
                        content=delta.get("content") or "",
                        reasoning=delta.get("reasoning_content") or delta.get("reasoning") or "",
                        tool_calls=delta.get("tool_calls") or None,
                        finish_reason=choices[0].get("finish_reason"),
                        usage=usage,
                    )
        except httpx.TimeoutException as exc:
            raise UpstreamError(f"Timeout streaming from {self.provider['slug']}") from exc
        except httpx.TransportError as exc:
            raise UpstreamError(f"Cannot reach {self.base_url}: {exc.__class__.__name__}") from exc

    async def list_models(self, cred: Credential | None) -> list[dict[str, Any]]:
        """Live model discovery via GET {base}/models."""
        try:
            resp = await self.client.get(f"{self.base_url}/models", headers=self._headers(cred), timeout=20)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Cannot reach {self.base_url}: {exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            raise classify_http(resp.status_code, resp.text, resp.headers)
        data = resp.json()
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list) and isinstance(data, dict):
            items = data.get("models") or []
        models: list[dict[str, Any]] = []
        for item in items or []:
            mid = item.get("id") or item.get("name") if isinstance(item, dict) else str(item)
            if not mid:
                continue
            mid = str(mid).removeprefix("models/")
            pricing = item.get("pricing") if isinstance(item, dict) else None
            free = mid.endswith(":free") or bool(
                pricing and str(pricing.get("prompt")) in ("0", "0.0") and str(pricing.get("completion")) in ("0", "0.0"))
            models.append({"id": mid, "free": free})
        models.sort(key=lambda m: (not m["free"], m["id"]))
        return models
