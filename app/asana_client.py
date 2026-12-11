"""Asana REST API. Токен — ASANA_TOKEN в .env.

Дайджест руководителей пользуется только чтением (get_all). Запись (write) —
только помощник «✅ Asana: задачи», и только после подтверждения сотрудником.
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

BASE = "https://app.asana.com/api/1.0"


class AsanaError(Exception):
    pass


class AsanaClient:
    def __init__(self, token: str, concurrency: int = 6) -> None:
        self.token = token
        self._sem = asyncio.Semaphore(concurrency)
        self._session: aiohttp.ClientSession | None = None
        self.calls = 0

    async def __aenter__(self) -> "AsanaClient":
        self._session = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=60),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._session:
            await self._session.close()

    async def _get(self, path: str, params: dict) -> dict:
        assert self._session is not None
        for attempt in range(4):
            async with self._sem:
                self.calls += 1
                async with self._session.get(BASE + path, params=params) as resp:
                    if resp.status == 429:  # лимит запросов — ждём, сколько просит Asana
                        wait = float(resp.headers.get("Retry-After", "5"))
                        logging.warning("Asana: лимит запросов, жду %s с", wait)
                    elif resp.status >= 500:
                        wait = 2 * (attempt + 1)
                    elif resp.status != 200:
                        text = await resp.text()
                        raise AsanaError(f"{path}: HTTP {resp.status}: {text[:300]}")
                    else:
                        return await resp.json()
            await asyncio.sleep(wait)
        raise AsanaError(f"{path}: Asana не ответила после повторов")

    async def get_all(self, path: str, params: dict) -> list[dict]:
        """GET со всеми страницами (limit=100, next_page.offset)."""
        out, p = [], dict(params, limit=100)
        while True:
            data = await self._get(path, p)
            out.extend(data.get("data") or [])
            nxt = (data.get("next_page") or {}).get("offset")
            if not nxt:
                return out
            p = dict(p, offset=nxt)

    async def get_one(self, path: str, params: dict) -> dict:
        return (await self._get(path, params)).get("data") or {}

    async def write(self, method: str, path: str, data: dict) -> dict:
        """POST/PUT. Используется ТОЛЬКО помощником после кнопки «Подтвердить»."""
        assert self._session is not None and method in ("POST", "PUT")
        async with self._sem:
            self.calls += 1
            async with self._session.request(method, BASE + path, json={"data": data}) as resp:
                text = await resp.text()
                if resp.status not in (200, 201):
                    raise AsanaError(f"{method} {path}: HTTP {resp.status}: {text[:300]}")
                import json as _json

                return (_json.loads(text) or {}).get("data") or {}
