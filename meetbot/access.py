"""Доступ: бот отвечает только руководителям и (для /status) админу. Остальных молча
игнорирует — даже не отвечает «нет доступа» (ТЗ, раздел 5)."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import TelegramObject

from meetbot.config import MeetConfig, manager_by_tg

log = logging.getLogger(__name__)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, config: MeetConfig) -> None:
        self.config = config

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None
        manager = manager_by_tg(user.id)
        if manager is not None:
            data["manager"] = manager
            data["is_admin"] = False
        elif self.config.is_admin(user.id):
            data["manager"] = None
            data["is_admin"] = True
        else:
            log.info("Игнорирую постороннего: %s", user.id)
            return None
        return await handler(event, data)


class IsAdmin(Filter):
    """Сообщение от админа (Николая). Флаг ставит AccessMiddleware."""

    async def __call__(self, event: TelegramObject, is_admin: bool = False) -> bool:
        return is_admin


class IsManager(Filter):
    """Сообщение от руководителя (Ивана или Александра)."""

    async def __call__(self, event: TelegramObject, manager: Any = None) -> bool:
        return manager is not None
