"""Persistent Playwright browser profiles, one per web session.

The user logs in *themselves* in a visible window; the profile directory keeps them logged in.
We deliberately add no stealth/anti-detection flags (GEMINI.md rule 2).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from pathlib import Path
from typing import Any

from llm_bridge.core.errors import UpstreamError

log = logging.getLogger("llm_bridge.browser")

PLAYWRIGHT_HELP = ("Playwright is not installed. Run: pip install playwright && "
                   "python -m playwright install chromium")


class BrowserManager:
    def __init__(self, profiles_dir: Path, headless: bool = False, channel: str | None = None):
        self.profiles_dir = profiles_dir
        self.headless = headless
        # On Windows, Microsoft Edge is always present; using a real installed browser makes
        # provider logins far less likely to be refused than the bundled test Chromium.
        self.channel = channel if channel is not None else ("msedge" if sys.platform == "win32" else "")
        self._pw: Any = None
        self._contexts: dict[int, tuple[Any, bool]] = {}   # session_id -> (context, headless)
        self._locks: dict[int, asyncio.Lock] = {}
        self._start_lock = asyncio.Lock()

    @staticmethod
    def available() -> bool:
        try:
            import playwright  # noqa: F401
        except ImportError:
            return False
        return True

    def lock(self, session_id: int) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def profile_dir(self, session_id: int) -> Path:
        return self.profiles_dir / f"session-{session_id}"

    async def _playwright(self) -> Any:
        async with self._start_lock:
            if self._pw is None:
                try:
                    from playwright.async_api import async_playwright
                except ImportError as exc:
                    raise UpstreamError(PLAYWRIGHT_HELP) from exc
                self._pw = await async_playwright().start()
            return self._pw

    async def context(self, session_id: int, *, headless: bool | None = None) -> Any:
        """Return the (possibly already open) persistent context for a session."""
        want_headless = self.headless if headless is None else headless
        current = self._contexts.get(session_id)
        if current is not None:
            ctx, is_headless = current
            if is_headless == want_headless or (not is_headless and want_headless):
                return ctx  # a visible window is fine for headless work too
            await self.close(session_id)
        pw = await self._playwright()
        profile = self.profile_dir(session_id)
        profile.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "headless": want_headless,
            "viewport": {"width": 1280, "height": 900},
            "chromium_sandbox": True,
        }
        ctx = None
        if self.channel:
            try:
                ctx = await pw.chromium.launch_persistent_context(str(profile), channel=self.channel, **kwargs)
            except Exception as exc:  # channel not installed -> bundled Chromium
                log.info("Browser channel %s unavailable (%s); using bundled Chromium", self.channel, exc)
        if ctx is None:
            try:
                ctx = await pw.chromium.launch_persistent_context(str(profile), **kwargs)
            except Exception as exc:
                # Fallback without sandbox only if OS/container forbids Chromium's sandbox.
                log.info("Sandboxed launch failed (%s); retrying default launch", exc)
                kwargs.pop("chromium_sandbox", None)
                try:
                    ctx = await pw.chromium.launch_persistent_context(str(profile), **kwargs)
                except Exception as exc2:
                    raise UpstreamError(f"Cannot launch browser: {exc2}. {PLAYWRIGHT_HELP}") from exc2
        self._contexts[session_id] = (ctx, want_headless)
        return ctx

    async def page(self, session_id: int, *, headless: bool | None = None) -> Any:
        ctx = await self.context(session_id, headless=headless)
        return ctx.pages[0] if ctx.pages else await ctx.new_page()

    def is_open(self, session_id: int) -> bool:
        return session_id in self._contexts

    async def close(self, session_id: int) -> None:
        current = self._contexts.pop(session_id, None)
        if current is not None:
            with contextlib.suppress(Exception):
                await current[0].close()

    async def close_all(self) -> None:
        for sid in list(self._contexts):
            await self.close(sid)
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None
