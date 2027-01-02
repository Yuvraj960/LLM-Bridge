"""Optional Claude 'sessionKey' HTTP mode (no browser).

Uses the same endpoints the claude.ai web app uses. Claude.ai is behind Cloudflare, so plain HTTP
clients are often refused; in that case we raise HumanVerificationError and the user should switch
the session to browser mode. We do not attempt to evade Cloudflare.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from llm_bridge.adapters.base import Credential
from llm_bridge.adapters.web.prompt import format_prompt
from llm_bridge.core.errors import (
    HumanVerificationError,
    QuotaExhaustedError,
    SessionExpiredError,
    UnsupportedFeatureError,
    UpstreamError,
    classify_http,
)
from llm_bridge.core.models import ChatRequest, Chunk, Usage, estimate_tokens

BASE = "https://claude.ai/api"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")


def parse_claude_event(data: str) -> tuple[str, str | None]:
    """Return (text_delta, error_kind) for one SSE data payload."""
    try:
        obj = json.loads(data)
    except ValueError:
        return "", None
    etype = obj.get("type")
    if etype == "completion":
        return obj.get("completion") or "", None
    if etype == "content_block_delta":
        delta = obj.get("delta") or {}
        return (delta.get("text") or "") if delta.get("type", "text_delta") == "text_delta" else "", None
    if etype == "message_limit":
        limit = obj.get("message_limit") or {}
        return "", "quota" if limit.get("type") == "exceeded_limit" else None
    if etype == "error":
        return "", str((obj.get("error") or {}).get("message") or "error")
    return "", None


class ClaudeHttpMode:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self._orgs: dict[int, str] = {}

    def _headers(self, cred: Credential, accept: str = "application/json") -> dict[str, str]:
        key = (cred.secret or {}).get("sessionKey")
        if not key:
            raise SessionExpiredError("Missing Claude sessionKey")
        return {"Cookie": f"sessionKey={key}", "User-Agent": USER_AGENT, "Accept": accept,
                "Origin": "https://claude.ai", "Referer": "https://claude.ai/new",
                "Content-Type": "application/json"}

    @staticmethod
    def _raise_for(resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        text = resp.text[:300] if not resp.is_stream_consumed or resp.is_closed else ""
        if resp.status_code == 403 and ("cloudflare" in text.lower() or "just a moment" in text.lower()):
            raise HumanVerificationError("Cloudflare refused sessionKey HTTP mode — switch this session to browser mode")
        if resp.status_code in (401, 403):
            raise SessionExpiredError(f"Claude rejected the sessionKey (HTTP {resp.status_code})")
        raise classify_http(resp.status_code, text, resp.headers)

    async def _org(self, cred: Credential) -> str:
        if cred.row_id in self._orgs:
            return self._orgs[cred.row_id]
        resp = await self.client.get(f"{BASE}/organizations", headers=self._headers(cred), timeout=30)
        self._raise_for(resp)
        orgs: list[dict[str, Any]] = resp.json() or []
        if not orgs:
            raise SessionExpiredError("No Claude organization found for this sessionKey")
        chat_orgs = [o for o in orgs if "chat" in (o.get("capabilities") or [])]
        org = (chat_orgs or orgs)[0]["uuid"]
        self._orgs[cred.row_id] = org
        return org

    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        if req.uses_tools:
            raise UnsupportedFeatureError("Claude web does not support tool calling")
        prompt = format_prompt(req.messages)
        try:
            org = await self._org(cred)
            conv = str(uuid.uuid4())
            resp = await self.client.post(f"{BASE}/organizations/{org}/chat_conversations",
                                          json={"uuid": conv, "name": ""}, headers=self._headers(cred), timeout=30)
            self._raise_for(resp)
            body: dict[str, Any] = {"prompt": prompt, "timezone": "UTC", "attachments": [], "files": [],
                                    "rendering_mode": "messages"}
            param = (cred.meta or {}).get("_model_param")
            if param:
                body["model"] = param
            emitted = ""
            try:
                async with self.client.stream(
                        "POST", f"{BASE}/organizations/{org}/chat_conversations/{conv}/completion",
                        json=body, headers=self._headers(cred, "text/event-stream")) as sresp:
                    if sresp.status_code >= 400:
                        await sresp.aread()
                        self._raise_for(sresp)
                    async for line in sresp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        delta, err = parse_claude_event(line[5:].strip())
                        if err == "quota":
                            if not emitted:
                                raise QuotaExhaustedError("Claude free message limit reached")
                        elif err:
                            if not emitted:
                                raise UpstreamError(f"Claude error: {err}")
                        if delta:
                            emitted += delta
                            yield Chunk(content=delta)
            finally:
                with contextlib.suppress(Exception):
                    await self.client.delete(f"{BASE}/organizations/{org}/chat_conversations/{conv}",
                                             headers=self._headers(cred), timeout=10)
        except httpx.TimeoutException as exc:
            raise UpstreamError("Timeout talking to Claude") from exc
        except httpx.TransportError as exc:
            raise UpstreamError(f"Claude connection error: {exc.__class__.__name__}") from exc
        if not emitted:
            raise UpstreamError("Claude returned an empty reply")
        yield Chunk(finish_reason="stop", usage=Usage(estimate_tokens(prompt), estimate_tokens(emitted)))
