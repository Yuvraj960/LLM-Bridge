"""Adapter contract shared by every provider (API or web)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from llm_bridge.core.models import ChatRequest, Chunk, Completion, Usage


@dataclass
class Credential:
    """One way to call a provider: an API key, a web session, or anonymous (keyless local servers)."""

    kind: str                 # "key" | "web" | "anon"
    row_id: int | None
    provider: str             # provider slug
    label: str
    secret: Any = None        # api key (str) or credentials dict
    meta: dict[str, Any] | None = None  # e.g. web session row

    @property
    def health_key(self) -> str:
        return f"{self.kind}:{self.row_id}"

    @property
    def display(self) -> str:
        return f"{self.provider}#{self.label}"


class BaseAdapter:
    """Subclasses implement at least one of `complete` / `stream`; the other is derived."""

    supports_tools: bool = False

    async def complete(self, cred: Credential, model: str, req: ChatRequest) -> Completion:
        parts: list[str] = []
        reasoning: list[str] = []
        finish = "stop"
        usage: Usage | None = None
        async for chunk in self.stream(cred, model, req):
            parts.append(chunk.content)
            reasoning.append(chunk.reasoning)
            if chunk.finish_reason:
                finish = chunk.finish_reason
            if chunk.usage:
                usage = chunk.usage
        text = "".join(parts)
        from llm_bridge.core.models import estimate_tokens

        if usage is None:
            usage = Usage(sum(estimate_tokens(str(m.get("content", ""))) for m in req.messages),
                          estimate_tokens(text))
        return Completion(content=text, finish_reason=finish, usage=usage,
                          reasoning="".join(reasoning) or None)

    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        comp = await self.complete(cred, model, req)
        yield Chunk(content=comp.content, reasoning=comp.reasoning or "", tool_calls=None)
        yield Chunk(finish_reason=comp.finish_reason, usage=comp.usage)

    async def list_models(self, cred: Credential | None) -> list[dict[str, Any]]:
        return []

    async def test(self, cred: Credential, model: str) -> str:
        """Tiny end-to-end check used by the dashboard 'Test' buttons."""
        req = ChatRequest(model=model, messages=[{"role": "user", "content": "Reply with exactly: OK"}],
                          params={"max_tokens": 16})
        comp = await self.complete(cred, model, req)
        return comp.content.strip()[:200]
