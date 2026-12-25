"""Главное меню руководителей (ТЗ, раздел 12) и любой текст."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message

from meetbot.access import IsManager
from meetbot.config import Manager
from meetbot.handlers import check, qa, tasks
from meetbot.ingest import deliver_backlog
from meetbot.keyboards import BTN_CHECK, BTN_QUESTION, BTN_RECENT, BTN_TASKS, main_menu
from meetbot.services import Services


async def start(message: Message, manager: Manager, svc: Services) -> None:
    svc.reset_user(manager.tg_id)
    await message.answer(
        f"Здравствуйте, {manager.name}! Я бот ваших встреч.\n\n"
        "После каждой встречи пришлю краткое содержание и ссылку на полный транскрипт.\n"
        "📝 Поставить задачи — по договорённостям со встречи, в Asana, только по вашей кнопке.\n"
        "✅ Проверить договорённости — что выполнено, что в работе, что просрочено.\n"
        "❓ Вопрос по встрече — или просто напишите вопрос, поищу по встречам за 3 недели.\n"
        "🗓 Последние встречи — список за неделю со ссылками.\n\n"
        "Можно писать и обычным текстом: «Поставь задачи по последней встрече», "
        "«Что с договорённостями с планёрки продаж?»",
        reply_markup=main_menu(),
    )
    if manager.test:
        await message.answer("🧪 Это ваш тестовый дубль: всё как у Ивана и Александра, видны встречи обоих. "
                             "Задачи в Asana не ставятся, напоминания сотрудникам не уходят — бот показывает, "
                             "что было бы сделано. Выключить: /copy_off. Ваши команды: /status, /people, "
                             "/google_check, /tldv_sample.")
        return
    await deliver_backlog(svc.db, message.bot, manager)


async def on_tasks(message: Message, manager: Manager, svc: Services) -> None:
    svc.reset_user(manager.tg_id)
    await tasks.open_tasks(message, svc, manager)


async def on_check(message: Message, manager: Manager, svc: Services) -> None:
    svc.reset_user(manager.tg_id)
    await check.open_check(message, svc, manager)


async def on_question(message: Message, manager: Manager, svc: Services) -> None:
    svc.reset_user(manager.tg_id)
    await qa.open_qa(message, svc, manager)


async def on_recent(message: Message, manager: Manager, svc: Services) -> None:
    svc.reset_user(manager.tg_id)
    await check.recent(message, svc, manager)


async def on_text(message: Message, manager: Manager, svc: Services) -> None:
    await qa.route_text(message, svc, manager)


async def on_other(message: Message) -> None:
    await message.answer("Пока понимаю только текст. Напишите, пожалуйста, сообщением.", reply_markup=main_menu())


async def noop(cb: CallbackQuery) -> None:
    await cb.answer()


def build_router() -> Router:
    """Новый роутер на каждый Dispatcher (в тестах их несколько)."""
    router = Router()
    router.message.filter(IsManager())
    router.callback_query.filter(IsManager())
    router.message.register(start, CommandStart())
    router.message.register(on_tasks, F.text == BTN_TASKS)
    router.message.register(on_check, F.text == BTN_CHECK)
    router.message.register(on_question, F.text == BTN_QUESTION)
    router.message.register(on_recent, F.text == BTN_RECENT)
    router.message.register(on_text, F.text)
    router.message.register(on_other)
    router.callback_query.register(noop, F.data == "noop")
    return router
