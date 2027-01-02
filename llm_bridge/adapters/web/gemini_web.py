"""Gemini web adapter: calls gemini.google.com over HTTPS with the user's own cookies.

Protocol notes (aligned with HanaokaYuzu/Gemini-API v2.1+ and gemini-web2api):
1. Use an isolated per-request httpx.AsyncClient cookie jar so sessions never collide.
2. Fetch base google.com cookies if needed, then GET /app to read WIZ_global_data tokens
   (SNlM0e, cfb2h, FdrFJe). Since April 2026 Google sometimes omits SNlM0e from initial HTML,
   so we allow proceeding without `at` when the page is otherwise authenticated.
3. POST StreamGenerate with form fields (`f.req`, plus `at` if present) and parse `wrb.fr` frames.
4. Only call accounts.google.com/RotateCookies after ROTATE_EVERY seconds (never immediately on
   first use of freshly pasted cookies), using proper accounts.google.com headers.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from llm_bridge.adapters.base import BaseAdapter, Credential
from llm_bridge.adapters.web.prompt import format_prompt
from llm_bridge.core.errors import (
    ModelNotFoundError,
    QuotaExhaustedError,
    RateLimitError,
    SessionExpiredError,
    UnsupportedFeatureError,
    UpstreamError,
    classify_http,
)
from llm_bridge.core.models import ChatRequest, Chunk, Usage, estimate_tokens

GOOGLE_HOME_URL = "https://www.google.com/"
APP_URL = "https://gemini.google.com/app"
GENERATE_URL = ("https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/"
                "StreamGenerate")
ROTATE_URL = "https://accounts.google.com/RotateCookies"
MODEL_HEADER = "x-goog-ext-525001261-jspb"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Origin": "https://gemini.google.com",
    "Referer": "https://gemini.google.com/",
    "X-Same-Domain": "1",
}
ROTATE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Origin": "https://accounts.google.com",
    "Referer": "https://accounts.google.com/",
    "Content-Type": "text/plain;charset=UTF-8",
}
REQUIRED_COOKIE = "__Secure-1PSID"
# Known Gemini web error codes (from HanaokaYuzu/Gemini-API).
ERROR_CODES = {1037: QuotaExhaustedError, 1050: ModelNotFoundError, 1052: ModelNotFoundError,
               1060: RateLimitError}
TOKEN_TTL = 600        # seconds before re-reading /app tokens
ROTATE_EVERY = 1800    # 30 min — rotating too aggressively triggers Google 429 / invalidation


def parse_cookie_string(raw: str) -> dict[str, str]:
    """Accept Cookie headers, newline pairs, DevTools table rows, JSON dicts, or Cookie-Editor JSON arrays."""
    raw = raw.strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        parsed = json.loads(raw)
        return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(v).strip()}
    if raw.startswith("["):
        arr = json.loads(raw)
        out: dict[str, str] = {}
        for item in arr:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                out[str(item["name"]).strip()] = str(item["value"]).strip()
        return out

    # Strip optional leading "Cookie:" header label
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()

    cookies: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # Handle tab-separated rows copied directly from Chrome/Edge DevTools Cookies table
        if "\t" in line:
            cols = [c.strip() for c in line.split("\t")]
            if len(cols) >= 2 and cols[0] and cols[1] and "=" not in cols[0]:
                cookies[cols[0]] = cols[1].strip('"')
                continue
        for part in line.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"')
                if k and v:
                    cookies[k] = v
    return cookies


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _dig(obj: Any, *path: int) -> Any:
    for idx in path:
        if not isinstance(obj, list) or len(obj) <= idx:
            return None
        obj = obj[idx]
    return obj


def parse_frames(line: str) -> tuple[str | None, int | None]:
    """Parse one response line. Returns (cumulative_text or None, error_code or None)."""
    line = line.strip()
    if not line.startswith("["):
        return None, None
    try:
        payload = json.loads(line)
    except ValueError:
        return None, None
    text: str | None = None
    code: int | None = None
    for frame in payload if isinstance(payload, list) else []:
        if not isinstance(frame, list) or not frame or frame[0] != "wrb.fr":
            continue
        inner_raw = _dig(frame, 2)
        if isinstance(inner_raw, str):
            try:
                inner = json.loads(inner_raw)
            except ValueError:
                continue
            candidate_text = _dig(inner, 4, 0, 1, 0)
            if isinstance(candidate_text, str):
                text = candidate_text
        else:
            maybe = _dig(frame, 5, 2, 0, 1, 0)
            if isinstance(maybe, int):
                code = maybe
    return text, code


class GeminiWebAdapter(BaseAdapter):
    supports_tools = False

    def __init__(self, client: httpx.AsyncClient,
                 save_cookies: Callable[[int, dict[str, str]], Awaitable[None]] | None = None):
        self.client = client
        self.save_cookies = save_cookies
        self._tokens: dict[int, tuple[float, dict[str, str]]] = {}
        self._rotated: dict[int, float] = {}

    # ------------------------------------------------------------------ session helpers
    def _cookies(self, cred: Credential) -> dict[str, str]:
        cookies = {k: v for k, v in (cred.secret or {}).items() if v}
        if not cookies.get(REQUIRED_COOKIE):
            raise SessionExpiredError("Missing __Secure-1PSID cookie — paste fresh cookies from your browser")
        return cookies

    def _new_session_client(self, cookies: dict[str, str]) -> httpx.AsyncClient:
        jar = httpx.Cookies()
        for k, v in cookies.items():
            jar.set(k, v, domain=".google.com", path="/")
        return httpx.AsyncClient(
            cookies=jar,
            timeout=self.client.timeout,
            follow_redirects=True,
        )

    async def _persist_if_changed(self, cred: Credential, before: dict[str, str],
                                  after: dict[str, str]) -> dict[str, str]:
        if after != before:
            cred.secret = after
            if self.save_cookies and cred.row_id is not None:
                await self.save_cookies(cred.row_id, after)
        return after

    @staticmethod
    def _merge_set_cookies(cookies: dict[str, str], resp: httpx.Response) -> dict[str, str]:
        updated = dict(cookies)
        for raw in resp.headers.get_list("set-cookie"):
            name, _, rest = raw.partition("=")
            name = name.strip()
            value = rest.split(";", 1)[0].strip()
            if (name.startswith("__Secure-1PSID") or name in ("NID", "SOCS", "AEC")) and value:
                updated[name] = value
        return updated

    async def _maybe_rotate(self, session: httpx.AsyncClient, cred: Credential,
                            cookies: dict[str, str]) -> dict[str, str]:
        """Refresh __Secure-1PSIDTS periodically — never on the very first call of fresh cookies."""
        now = time.time()
        last = self._rotated.get(cred.row_id)
        if last is None:
            self._rotated[cred.row_id] = now
            return cookies
        if now - last < ROTATE_EVERY:
            return cookies
        self._rotated[cred.row_id] = now
        try:
            resp = await session.post(
                ROTATE_URL,
                content='[000,"-0000000000000000000"]',
                headers=ROTATE_HEADERS,
                timeout=20,
            )
        except httpx.HTTPError:
            return cookies
        if resp.status_code != 200:
            return cookies
        updated = self._merge_set_cookies(cookies, resp)
        return await self._persist_if_changed(cred, cookies, updated)

    async def _tokens_for(self, session: httpx.AsyncClient, cred: Credential,
                          cookies: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        cached = self._tokens.get(cred.row_id)
        if cached and time.time() - cached[0] < TOKEN_TTL:
            return cached[1], cookies

        # Seed base google.com cookies (e.g. NID) when user only pasted __Secure-1PSID* cookies.
        if "NID" not in cookies:
            try:
                init_resp = await session.get(GOOGLE_HOME_URL, headers={"User-Agent": USER_AGENT}, timeout=15)
                cookies = self._merge_set_cookies(cookies, init_resp)
            except httpx.HTTPError:
                pass

        try:
            resp = await session.get(APP_URL, headers=BASE_HEADERS, timeout=30)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Cannot reach Gemini: {exc.__class__.__name__}") from exc
        if resp.status_code >= 400:
            raise classify_http(resp.status_code, "Gemini app page")
        final_url = str(resp.url)
        if "accounts.google.com" in final_url:
            raise SessionExpiredError(
                "Gemini redirected to Google sign-in — cookies are expired or invalidated. "
                "Sign into gemini.google.com in a fresh Incognito window, copy cookies, then close that window."
            )

        cookies = await self._persist_if_changed(cred, cookies, self._merge_set_cookies(cookies, resp))
        html = resp.text
        tokens: dict[str, str] = {}
        at = re.search(r'"SNlM0e"\s*:\s*"([^"]+)"', html)
        if at:
            tokens["at"] = at.group(1)
        for key, name in (("bl", "cfb2h"), ("sid", "FdrFJe")):
            m = re.search(rf'"{name}"\s*:\s*"([^"]+)"', html)
            if m:
                tokens[key] = m.group(1)

        # Since April 2026 Google sometimes omits SNlM0e in initial HTML (HanaokaYuzu/Gemini-API v2.1).
        # Only fail here if the page has neither SNlM0e nor Gemini's app shell tokens.
        if not tokens:
            raise SessionExpiredError(
                "Gemini app page returned no session tokens (SNlM0e/cfb2h/FdrFJe). "
                "Cookies may be expired, incomplete (include __Secure-1PSIDTS & __Secure-1PSIDCC), "
                "or invalidated by an open browser tab."
            )
        self._tokens[cred.row_id] = (time.time(), tokens)
        return tokens, cookies

    # ------------------------------------------------------------------ adapter API
    async def stream(self, cred: Credential, model: str, req: ChatRequest) -> AsyncIterator[Chunk]:
        if req.uses_tools:
            raise UnsupportedFeatureError("Gemini web does not support tool calling")
        cookies = self._cookies(cred)
        prompt = format_prompt(req.messages)

        async with self._new_session_client(cookies) as session:
            cookies = await self._maybe_rotate(session, cred, cookies)
            tokens, cookies = await self._tokens_for(session, cred, cookies)

            params = {"hl": "en", "_reqid": str(random.randint(10000, 99999)), "rt": "c"}
            if tokens.get("bl"):
                params["bl"] = tokens["bl"]
            if tokens.get("sid"):
                params["f.sid"] = tokens["sid"]
            f_req = json.dumps([None, json.dumps([[prompt], None, None])])
            form_data: dict[str, str] = {"f.req": f_req}
            if tokens.get("at"):
                form_data["at"] = tokens["at"]
            headers = {**BASE_HEADERS, "Content-Type": "application/x-www-form-urlencoded;charset=utf-8"}
            model_param = (cred.meta or {}).get("_model_param")
            if model_param:
                headers[MODEL_HEADER] = f'[1,null,null,null,"{model_param}"]'

            emitted = ""
            error_code: int | None = None
            try:
                async with session.stream("POST", GENERATE_URL, params=params, headers=headers,
                                          data=form_data) as resp:
                    if resp.status_code in (401, 403):
                        self._tokens.pop(cred.row_id, None)
                        raise SessionExpiredError(f"Gemini rejected the session (HTTP {resp.status_code})")
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        raise classify_http(resp.status_code, body[:300], resp.headers)
                    cookies = await self._persist_if_changed(
                        cred, cookies, self._merge_set_cookies(cookies, resp))
                    async for line in resp.aiter_lines():
                        text, code = parse_frames(line)
                        if code is not None:
                            error_code = code
                        if text and len(text) > len(emitted) and text.startswith(emitted):
                            delta, emitted = text[len(emitted):], text
                            yield Chunk(content=delta)
                        elif text and not text.startswith(emitted) and len(text) >= len(emitted):
                            emitted = text
            except httpx.TimeoutException as exc:
                raise UpstreamError("Timeout talking to Gemini") from exc
            except httpx.TransportError as exc:
                raise UpstreamError(f"Gemini connection error: {exc.__class__.__name__}") from exc

        if not emitted:
            if error_code in ERROR_CODES:
                raise ERROR_CODES[error_code](f"Gemini error code {error_code}")
            self._tokens.pop(cred.row_id, None)
            raise SessionExpiredError(
                "Gemini returned no content — cookies may have been rotated/expired by an open tab "
                "or need __Secure-1PSIDTS + __Secure-1PSIDCC."
            )
        yield Chunk(finish_reason="stop", usage=Usage(estimate_tokens(prompt), estimate_tokens(emitted)))
