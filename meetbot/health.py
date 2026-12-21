"""Сбои внешних сервисов и сообщения админу (ТЗ, раздел 14).

По каждому источнику (tldv, google, asana, claude, telegram) считаем циклы со сбоем подряд.
Админу пишем, только когда сбой длится 3 цикла подряд, и один раз — когда прошёл.
"""
from __future__ import annotations

import html
import logging

from meetbot.db import Db

THRESHOLD = 3
log = logging.getLogger(__name__)


class Health:
    def __init__(self, db: Db, notify) -> None:
        self.db = db
        self.notify = notify  # async callable(text_html)

    def _get(self) -> dict:
        return self.db.get_state("health", {}) or {}

    async def ok(self, source: str) -> None:
        h = self._get()
        cur = h.get(source) or {}
        if cur.get("alerted"):
            await self._send(f"✅ Бот встреч: {source} снова работает.")
        if cur:
            h[source] = {}
            self.db.set_state("health", h)

    async def fail(self, source: str, err: Exception | str) -> None:
        h = self._get()
        cur = h.get(source) or {"count": 0, "alerted": False}
        cur["count"] = cur.get("count", 0) + 1
        cur["last_error"] = str(err)[:300]
        if cur["count"] >= THRESHOLD and not cur.get("alerted"):
            cur["alerted"] = True
            await self._send(f"⚠️ Бот встреч: {source} не работает {cur['count']} цикла подряд.\n"
                             f"Ошибка: {html.escape(cur['last_error'])}")
        h[source] = cur
        self.db.set_state("health", h)

    def summary(self) -> list[str]:
        return [f"{src}: сбоев подряд {v.get('count', 0)} — {v.get('last_error', '')[:80]}"
                for src, v in self._get().items() if v.get("count")]

    async def alert(self, text: str) -> None:
        """Разовое сообщение админу (не по циклам): ошибка встречи, новый формат и т.п."""
        await self._send(text)

    async def _send(self, text: str) -> None:
        try:
            await self.notify(text)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось написать админу: %s", text[:200])
