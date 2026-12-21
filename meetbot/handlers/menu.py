"""Главное меню руководителей. На шаге 1 разделы — заглушки."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import Message

from app.asana_assistant import detect_lang
from meetbot.access import IsManager
from meetbot.config import Manager
from meetbot.keyboards import MAIN_BUTTONS, main_menu



async def start(message: Message, manager: Manager) -> None:
    await message.answer(
        f"Здравствуйте, {manager.name}! Я бот ваших встреч.\n\n"
        "После каждой встречи пришлю краткое содержание и ссылку на транскрипт. "
        "По вашей команде поставлю задачи в Asana, проверю договорённости и отвечу "
        "на вопросы по встречам за последние 3 недели.\n\n"
        "Сейчас я в разработке: разделы меню заработают в ближайшие дни.",
        reply_markup=main_menu(),
    )


async def menu_stub(message: Message) -> None:
    await message.answer(
        f"Раздел «{message.text}» пока в разработке. Сообщу, когда заработает.",
        reply_markup=main_menu(),
    )


async def any_text(message: Message) -> None:
    if detect_lang(message.text or "") == "en":
        text = "Questions about meetings are coming soon — the bot is still being built."
    else:
        text = "Вопросы по встречам заработают позже — бот ещё в разработке."
    await message.answer(text, reply_markup=main_menu())


def build_router() -> Router:
    """Новый роутер на каждый Dispatcher (в тестах их несколько)."""
    router = Router()
    router.message.filter(IsManager())
    router.message.register(start, CommandStart())
    router.message.register(menu_stub, F.text.in_(MAIN_BUTTONS))
    router.message.register(any_text)
    return router
