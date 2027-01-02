"""Provider registry: presets, adapter lookup and credential listing."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import httpx

from llm_bridge.adapters.api.openai_compat import OpenAICompatAdapter
from llm_bridge.adapters.base import BaseAdapter, Credential

if TYPE_CHECKING:
    from llm_bridge.db.store import Store

# Fixed frontier web providers (adapters are registered by the Gateway).
WEB_PROVIDERS: dict[str, dict[str, str]] = {
    "gemini-web": {"name": "Google Gemini", "url": "https://gemini.google.com", "modes": "cookies"},
    "chatgpt-web": {"name": "OpenAI ChatGPT", "url": "https://chatgpt.com", "modes": "browser"},
    "claude-web": {"name": "Anthropic Claude", "url": "https://claude.ai", "modes": "browser,cookies"},
    "deepseek-web": {"name": "DeepSeek", "url": "https://chat.deepseek.com", "modes": "browser"},
}

# One-click API provider presets (all OpenAI-compatible). Seeded on startup if missing.
PRESETS: list[dict[str, Any]] = [
    {"slug": "openrouter", "name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
     "key_required": True, "docs_url": "https://openrouter.ai/keys",
     "extra_headers": {"HTTP-Referer": "https://github.com/Yuvraj960/LLM-Bridge", "X-Title": "LLM-Bridge"}},
    {"slug": "groq", "name": "Groq", "base_url": "https://api.groq.com/openai/v1",
     "key_required": True, "docs_url": "https://console.groq.com/keys"},
    {"slug": "nvidia", "name": "NVIDIA Build (NIM)", "base_url": "https://integrate.api.nvidia.com/v1",
     "key_required": True, "docs_url": "https://build.nvidia.com"},
    {"slug": "google-ai-studio", "name": "Google AI Studio",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "key_required": True, "docs_url": "https://aistudio.google.com/apikey"},
    {"slug": "cerebras", "name": "Cerebras", "base_url": "https://api.cerebras.ai/v1",
     "key_required": True, "docs_url": "https://cloud.cerebras.ai"},
    {"slug": "mistral", "name": "Mistral (La Plateforme)", "base_url": "https://api.mistral.ai/v1",
     "key_required": True, "docs_url": "https://console.mistral.ai/api-keys"},
    {"slug": "ollama", "name": "Ollama (local)", "base_url": "http://localhost:11434/v1",
     "key_required": False, "docs_url": "https://ollama.com"},
    {"slug": "lmstudio", "name": "LM Studio (local)", "base_url": "http://localhost:1234/v1",
     "key_required": False, "docs_url": "https://lmstudio.ai"},
]

USABLE_WEB_STATUSES = {"healthy", "cooldown", "quota_exhausted", "error"}


class ProviderRegistry:
    def __init__(self, store: Store, client: httpx.AsyncClient):
        self.store = store
        self.client = client
        self.web_adapters: dict[str, BaseAdapter] = {}
        self.overrides: dict[str, BaseAdapter] = {}  # used by tests

    async def seed_presets(self) -> None:
        for p in PRESETS:
            if await self.store.get_provider_by_slug(p["slug"]) is None:
                await self.store.create_provider(
                    p["slug"], p["name"], p["base_url"], key_required=p["key_required"],
                    extra_headers=p.get("extra_headers"), is_preset=True, docs_url=p.get("docs_url"))

    def is_web(self, slug: str) -> bool:
        return slug in WEB_PROVIDERS

    async def known_slugs(self) -> set[str]:
        return set(WEB_PROVIDERS) | {p["slug"] for p in await self.store.list_providers()}

    async def adapter(self, slug: str) -> BaseAdapter | None:
        if slug in self.overrides:
            return self.overrides[slug]
        if slug in WEB_PROVIDERS:
            return self.web_adapters.get(slug)
        provider = await self.store.get_provider_by_slug(slug)
        if provider is None or not provider["enabled"]:
            return None
        return OpenAICompatAdapter(provider, self.client)

    async def credentials(self, slug: str) -> list[Credential]:
        """Enabled credentials for a provider, least-recently-used first (natural key rotation)."""
        creds: list[tuple[float, Credential]] = []
        if slug in WEB_PROVIDERS:
            for row in await self.store.list_web_sessions(slug):
                if not row["enabled"] or row["status"] not in USABLE_WEB_STATUSES | {"needs_reauth"}:
                    continue
                secret = self.store.web_credentials(row) if row["auth_mode"] == "cookies" else None
                creds.append((row["last_used_at"] or 0, Credential("web", row["id"], slug, row["label"],
                                                                   secret=secret, meta=row)))
        else:
            provider = await self.store.get_provider_by_slug(slug)
            if provider is None or not provider["enabled"]:
                return []
            keys = [k for k in await self.store.list_keys(provider["id"]) if k["enabled"]]
            for k in keys:
                creds.append((k["last_used_at"] or 0, Credential("key", k["id"], slug, k["label"],
                                                                 secret=self.store.key_secret(k))))
            if not keys and not provider["key_required"]:
                creds.append((0, Credential("anon", provider["id"], slug, "local")))
        creds.sort(key=lambda c: c[0])
        return [c for _, c in creds]

    async def mark_used(self, cred: Credential) -> None:
        now = time.time()
        if cred.kind == "web":
            row = await self.store.get_web_session(cred.row_id)
            if row:
                await self.store.update_web_session(cred.row_id, last_used_at=now,
                                                    requests_count=row["requests_count"] + 1)
        elif cred.kind == "key":
            row = await self.store.get_key(cred.row_id)
            if row:
                await self.store.update_key(cred.row_id, last_used_at=now, requests_count=row["requests_count"] + 1)

    async def has_usable_credentials(self, slug: str) -> bool:
        return bool(await self.credentials(slug))
