"""Клиент tl;dv API (ТЗ, раздел 4). Только чтение.

Адрес API — TLDV_BASE_URL (по умолчанию https://pasta.tldv.io). Структуру ответов
берём из образцов в meetbot/tests/fixtures/ (команда /tldv_sample), не по памяти.
"""
from __future__ import annotations

import aiohttp

from meetbot.retry import ApiError, parse_retry_after, with_retries

USER_AGENT = "IO-MeetBot/1.0"
DEFAULT_BASE = "https://pasta.tldv.io"


class TldvClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE) -> None:
        self.api_key = api_key
        self.base = base_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "TldvClient":
        self._session = aiohttp.ClientSession(
            headers={"x-api-key": self.api_key, "User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=60),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._session:
            await self._session.close()

    async def _get_once(self, path: str, params: dict | None) -> dict:
        assert self._session is not None, "use: async with TldvClient(...)"
        try:
            async with self._session.get(self.base + path, params=params or {}) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
                text = (await resp.text())[:300]
                raise ApiError("tl;dv", resp.status, text, parse_retry_after(resp.headers.get("Retry-After")))
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ApiError("tl;dv", 0, f"сеть: {type(err).__name__}: {err}") from err

    async def get(self, path: str, params: dict | None = None) -> dict:
        return await with_retries(lambda: self._get_once(path, params), f"tl;dv {path}")

    async def meetings(self, params: dict | None = None) -> dict:
        return await self.get("/v1alpha1/meetings", params)

    async def transcript(self, meeting_id: str) -> dict:
        return await self.get(f"/v1alpha1/meetings/{meeting_id}/transcript")

    async def notes(self, meeting_id: str) -> dict:
        return await self.get(f"/v1alpha1/meetings/{meeting_id}/notes")
