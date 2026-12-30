"""Доступ: бот отвечает только руководителям и (для /status) админу. Остальных молча
игнорирует — даже не отвечает «нет доступа» (ТЗ, раздел 5)."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import TelegramObject

from meetbot.config import MeetConfig, manager_by_tg, observer, subscriber_by_tg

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
            svc = data.get("svc")
            on = svc is not None and mirror_enabled(svc.db)
            data["manager"] = observer(user.id) if on else None  # дубль: то же меню, что у руководителей
            data["is_admin"] = True
        elif subscriber_by_tg(user.id) is not None:
            data["manager"] = None
            data["is_admin"] = False
            data["subscriber"] = subscriber_by_tg(user.id)  # только /start, остальное молча игнорируем
        else:
            log.info("Игнорирую постороннего: %s", user.id)
            return None
        return await handler(event, data)


def mirror_enabled(db) -> bool:
    """Режим дубля для админа (/copy_on): state «admin_copy» = {"on": true, "since": ISO}."""
    state = db.get_state("admin_copy") or {}
    return bool(state.get("on")) if isinstance(state, dict) else bool(state)


class IsAdmin(Filter):
    """Сообщение от админа (Николая). Флаг ставит AccessMiddleware."""

    async def __call__(self, event: TelegramObject, is_admin: bool = False) -> bool:
        return is_admin


class IsSubscriber(Filter):
    """Сотрудник из SUBSCRIBERS (копии своих планёрок)."""

    async def __call__(self, event: TelegramObject, subscriber: Any = None) -> bool:
        return subscriber is not None


class IsManager(Filter):
    """Сообщение от руководителя (Ивана или Александра)."""

    async def __call__(self, event: TelegramObject, manager: Any = None) -> bool:
        return manager is not None
