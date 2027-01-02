"""Interactive user-driven browser login flows for all 4 frontier web labs.

How it works (no anti-bot / CAPTCHA bypass — user signs in directly in a visible browser):
- Gemini: launches visible Chromium -> navigates to gemini.google.com/app -> waits until
  __Secure-1PSID appears -> persists encrypted cookies into SQLite -> closes the browser.
- ChatGPT / Claude / DeepSeek: launches visible Chromium backed by the session's persistent
  profile directory -> navigates to login URL -> waits until auth cookie or localStorage token
  appears -> marks session healthy (profile keeps login across restarts).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from llm_bridge.adapters.web.browser_manager import BrowserManager
from llm_bridge.adapters.web.gemini_web import REQUIRED_COOKIE
from llm_bridge.adapters.web.sites import GEMINI_COOKIE_URLS, GEMINI_LOGIN_URL, SITES

if TYPE_CHECKING:
    from llm_bridge.db.store import Store
    from llm_bridge.router.health import HealthTracker

log = logging.getLogger("llm_bridge.login")

LOGIN_TIMEOUT_SECONDS = 300


class LoginManager:
    def __init__(self, store: Store, browsers: BrowserManager, health: HealthTracker):
        self.store = store
        self.browsers = browsers
        self.health = health
        self._tasks: dict[int, asyncio.Task[None]] = {}

    def is_pending(self, session_id: int) -> bool:
        task = self._tasks.get(session_id)
        return task is not None and not task.done()

    def any_pending(self) -> bool:
        return any(not t.done() for t in self._tasks.values())

    async def start_login(self, session_id: int) -> None:
        """Spawn a background task opening a visible browser so the user can log in."""
        if self.is_pending(session_id):
            return
        row = await self.store.get_web_session(session_id)
        if row is None:
            raise ValueError(f"Web session {session_id} not found")
        await self.store.update_web_session(session_id, status="login_pending", last_error=None)
        task = asyncio.create_task(self._run_login(session_id, row["provider"]),
                                   name=f"login-{row['provider']}-{session_id}")
        self._tasks[session_id] = task

        def _cleanup(_t: asyncio.Task[None]) -> None:
            self._tasks.pop(session_id, None)

        task.add_done_callback(_cleanup)

    async def cancel_all(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()

    async def _run_login(self, session_id: int, provider: str) -> None:
        try:
            async with self.browsers.lock(session_id):
                if provider == "gemini-web":
                    await self._login_gemini(session_id)
                elif provider in SITES:
                    await self._login_site(session_id, provider)
                else:
                    raise ValueError(f"Unknown web provider: {provider}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = str(exc)
            if "has been closed" in msg or "TargetClosedError" in exc.__class__.__name__:
                msg = "Browser window was closed before sign-in completed."
            log.warning("Login failed for session %s (%s): %s", session_id, provider, msg)
            await self.store.update_web_session(session_id, status="needs_reauth",
                                                last_error=f"Login failed: {msg}"[:300])

    async def _login_gemini(self, session_id: int) -> None:
        ctx = await self.browsers.context(session_id, headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(GEMINI_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)

        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        cookies: dict[str, str] = {}
        while time.monotonic() < deadline:
            raw = await ctx.cookies(GEMINI_COOKIE_URLS)
            jar = {c["name"]: c["value"] for c in raw if c.get("value")}
            if jar.get(REQUIRED_COOKIE) and "gemini.google.com" in (page.url or ""):
                # Give Google a brief beat to also settle __Secure-1PSIDTS.
                await asyncio.sleep(2.0)
                raw = await ctx.cookies(GEMINI_COOKIE_URLS)
                cookies = {c["name"]: c["value"] for c in raw if c.get("value")}
                break
            await asyncio.sleep(1.5)

        await self.browsers.close(session_id)
        if not cookies.get(REQUIRED_COOKIE):
            raise TimeoutError(f"Timed out after {LOGIN_TIMEOUT_SECONDS}s waiting for Gemini sign-in")

        await self.store.set_web_credentials(session_id, cookies)
        await self.store.update_web_session(session_id, auth_mode="cookies", status="healthy",
                                            cooldown_until=None, last_error=None)
        await self.health.reset(f"web:{session_id}")
        log.info("Gemini web session %s logged in successfully", session_id)

    async def _login_site(self, session_id: int, provider: str) -> None:
        spec = SITES[provider]
        ctx = await self.browsers.context(session_id, headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(spec.login_url, wait_until="domcontentloaded", timeout=45000)

        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        logged_in = False
        while time.monotonic() < deadline:
            if await self._site_is_logged_in(ctx, page, spec):
                await asyncio.sleep(2.0)
                logged_in = True
                break
            await asyncio.sleep(1.5)

        if not logged_in:
            raise TimeoutError(f"Timed out after {LOGIN_TIMEOUT_SECONDS}s waiting for {spec.name} sign-in")

        await self.store.update_web_session(
            session_id,
            auth_mode="browser",
            profile_dir=str(self.browsers.profile_dir(session_id)),
            status="healthy",
            cooldown_until=None,
            last_error=None,
        )
        await self.health.reset(f"web:{session_id}")
        log.info("%s web session %s logged in successfully", spec.name, session_id)

    @staticmethod
    async def _site_is_logged_in(ctx: Any, page: Any, spec: Any) -> bool:
        url = (page.url or "").lower()
        if any(m in url for m in spec.login_url_markers):
            return False
        if spec.auth_cookie_prefixes:
            urls = [spec.auth_cookie_url] if spec.auth_cookie_url else None
            try:
                cookies = await ctx.cookies(urls)
                for c in cookies:
                    if any(c["name"].startswith(p) for p in spec.auth_cookie_prefixes) and c.get("value"):
                        return True
            except Exception:
                pass
        if spec.auth_js_check:
            try:
                if await page.evaluate(spec.auth_js_check):
                    return True
            except Exception:
                pass
        return False
