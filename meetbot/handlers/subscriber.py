"""Сотрудники с копиями своих планёрок (config.SUBSCRIBERS, например Ева).

Меню и функций бота у них нет: на /start — короткое пояснение и пропущенные планёрки,
всё остальное молча игнорируется (доступ к встречам — только руководителям)."""
from __future__ import annotations

from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message, ReplyKeyboardRemove

from meetbot.access import IsSubscriber
from meetbot.config import Subscriber
from meetbot.ingest import deliver_subscriber_backlog
from meetbot.services import Services


async def start(message: Message, subscriber: Subscriber, svc: Services) -> None:
    names = " и ".join(f"«{t}»" for t in subscriber.series)
    await message.answer(
        f"Здравствуйте, {subscriber.name}! Это бот встреч. Сюда будут приходить краткое содержание "
        f"и ссылка на полный транскрипт планёрок {names} — после каждой встречи.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await deliver_subscriber_backlog(svc.db, message.bot, subscriber)


def build_router() -> Router:
    r = Router()
    r.message.filter(IsSubscriber())
    r.message.register(start, CommandStart())
    return r
