"""Browser-driven adapter for ChatGPT, Claude and DeepSeek web UIs.

It types the (flattened) prompt into the real web app inside the user's own logged-in browser
profile and reads the reply from the page, streaming deltas as the text grows. Any login wall,
verification page or usage-limit banner becomes a typed error so the fallback engine can move on.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from llm_bridge.adapters.base import BaseAdapter, Credential
from llm_bridge.adapters.web.browser_manager import BrowserManager
from llm_bridge.adapters.web.prompt import format_prompt
from llm_bridge.adapters.web.sites import EXTRACT_MARKDOWN_JS, VERIFICATION_MARKERS, SiteSpec
from llm_bridge.core.errors import (
    HumanVerificationError,
    QuotaExhaustedError,
    SessionExpiredError,
    UnsupportedFeatureError,
    UpstreamError,
)
from llm_bridge.core.models import ChatRequest, Chunk, Usage, estimate_tokens

FIRST_TOKEN_TIMEOUT = 90.0
TOTAL_TIMEOUT = 300.0
POLL = 0.35


class BrowserChatAdapter(BaseAdapter):
    supports_tools = False

    def __init__(self, spec: SiteSpec, browsers: BrowserManager, headless: Callable[[], bool]):
        self.spec = spec
        self.browsers = browsers
        self.headless = headless

    # ------------------------------------------------------------------ page checks
    async def _body_text(self, page: Any) -> str:
        try:
            return (await page.evaluate("document.body ? document.body.innerText : ''") or "").lower()
        except Exception:
            return ""

    async def _check_blockers(self, page: Any) -> None:
        url = (page.url or "").lower()
        if any(m in url for m in self.spec.login_url_markers):
            raise SessionExpiredError(f"{self.spec.name} shows a login page — log in again from the dashboard")
        if "challenges.cloudflare.com" in url or "/cdn-cgi/challenge" in url:
            raise HumanVerificationError(f"{self.spec.name} requires human verification")
        if self.spec.login_wall_selector:
            try:
                if await page.locator(self.spec.login_wall_selector).count():
                    raise SessionExpiredError(f"{self.spec.name} session is logged out")
            except SessionExpiredError:
                raise
            except Exception:
                pass
        title = ""
        try:
            title = (await page.title() or "").lower()
        except Exception:
            pass
        if any(m in title for m in VERIFICATION_MARKERS):
            raise HumanVerificationError(f"{self.spec.name} requires human verification "
                                         "(open the session window from the dashboard and complete it)")

    async def _limit_hit(self, page: Any, prompt: str) -> bool:
        body = (await self._body_text(page)).replace(prompt.lower(), "")
        return any(m in body for m in self.spec.limit_markers)

    async def _extract(self, page: Any) -> str:
        try:
            return await page.evaluate(EXTRACT_MARKDOWN_JS, self.spec.assistant_selector) or ""
        except Exception:
            return ""

    async def _is_generating(self, page: Any) -> bool:
        if not self.spec.generating_selector:
            return False
        try:
            return await page.locator(self.spec.generating_selector).count() > 0
        except Exception:
            return False

    async def _send(self, page: Any, prompt: str) -> None:
        box = page.locator(self.spec.input_selector).first
        try:
            await box.wait_for(state="visible", timeout=20000)
        except Exception as exc:
            await self._check_blockers(page)
            raise UpstreamError(f"{self.spec.name}: input box not found (UI may have changed; "
                                "update adapters/web/sites.py)") from exc
        await box.click()
        await box.fill(prompt)
        if self.spec.send_selector:
            button = page.locator(self.spec.send_selector).first
            try:
                await button.wait_for(state="visible", timeout=5000)
                for _ in range(20):
                    if await button.is_enabled():
                        break
                    await asyncio.sleep(0.15)
                await button.click()
                return
            except Exception:
                pass  # fall back to Enter
        await box.press("Enter")

    # ------------------------------------------------------------------ adapter API
    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        if req.uses_tools:
            raise UnsupportedFeatureError(f"{self.spec.name} web does not support tool calling")
        prompt = format_prompt(req.messages)
        param = (cred.meta or {}).get("_model_param")
        async with self.browsers.lock(cred.row_id):
            page = await self.browsers.page(cred.row_id, headless=self.headless())
            try:
                await page.goto(self.spec.chat_url(param), wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                raise UpstreamError(f"Cannot open {self.spec.name}: {exc.__class__.__name__}") from exc
            await self._check_blockers(page)
            before = await page.locator(self.spec.assistant_selector).count()
            await self._send(page, prompt)

            # Wait for a new assistant message to appear.
            started = time.monotonic()
            while await page.locator(self.spec.assistant_selector).count() <= before:
                if time.monotonic() - started > FIRST_TOKEN_TIMEOUT:
                    await self._check_blockers(page)
                    if await self._limit_hit(page, prompt):
                        raise QuotaExhaustedError(f"{self.spec.name} usage limit reached")
                    raise UpstreamError(f"{self.spec.name} did not answer within {int(FIRST_TOKEN_TIMEOUT)}s")
                if time.monotonic() - started > 3 and int((time.monotonic() - started) / POLL) % 10 == 0:
                    await self._check_blockers(page)
                    if await self._limit_hit(page, prompt):
                        raise QuotaExhaustedError(f"{self.spec.name} usage limit reached")
                await asyncio.sleep(POLL)

            emitted = ""
            last_change = time.monotonic()
            while True:
                text = await self._extract(page)
                if text != emitted:
                    if text.startswith(emitted):
                        delta = text[len(emitted):]
                        if delta:
                            yield Chunk(content=delta)
                    emitted = text if text.startswith(emitted) or len(text) >= len(emitted) else emitted
                    last_change = time.monotonic()
                generating = await self._is_generating(page)
                idle = time.monotonic() - last_change
                if emitted and not generating and idle >= self.spec.settle_seconds:
                    break
                if not emitted and idle > FIRST_TOKEN_TIMEOUT:
                    if await self._limit_hit(page, prompt):
                        raise QuotaExhaustedError(f"{self.spec.name} usage limit reached")
                    raise UpstreamError(f"{self.spec.name} produced an empty reply")
                if time.monotonic() - started > TOTAL_TIMEOUT:
                    break
                await asyncio.sleep(POLL)

        yield Chunk(finish_reason="stop", usage=Usage(estimate_tokens(prompt), estimate_tokens(emitted)))


class ClaudeWebAdapter(BrowserChatAdapter):
    """Claude: browser mode by default; sessionKey HTTP mode when the session uses cookies."""

    def __init__(self, spec: SiteSpec, browsers: BrowserManager, headless: Callable[[], bool], http_mode: Any):
        super().__init__(spec, browsers, headless)
        self.http_mode = http_mode

    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        if cred.secret and (cred.meta or {}).get("auth_mode") == "cookies":
            async for chunk in self.http_mode.stream(cred, model, req):
                yield chunk
            return
        async for chunk in super().stream(cred, model, req):
            yield chunk
