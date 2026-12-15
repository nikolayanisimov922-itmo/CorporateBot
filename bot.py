"""Точка входа корпоративного бота.

Запуск локально:  python bot.py
Работает на «длинных опросах» (long polling) — публичный адрес не нужен.
Пока окно терминала открыто — бот отвечает. Закрыли — бот «спит».
"""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from app.billing import BillingMonitor
from app.claude_answer import ClaudeAnswerer
from app.expenses import ExpenseStore
from app.handlers import setup_routers
from app.management_data import SheetCache
from app.handlers.expenses import reminders_loop
from app.handlers.reimburse import reminders_loop as reimburse_loop
from app.handlers.meetings import meetings_loop
from app.handlers.wa_monitor import health_loop as wa_health_loop
from app.handlers.digest import digest_loop
from app.knowledge_service import KnowledgeService
from app.middlewares import RegisterUserMiddleware
from app.rag import Embedder, SearchIndex
from app.sheets import SheetsClient
from app.transcribe import Transcriber
from app.users import UserRegistry
from config import load_config


def _ensure_google_credentials_file(config) -> None:
    """На хостинге ключ удобно передавать переменной GOOGLE_CREDENTIALS_JSON.

    Если она задана, а файла нет — создаём файл из её содержимого.
    """
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    if creds_json and not os.path.exists(config.google_credentials_file):
        try:
            import pathlib

            pathlib.Path(config.google_credentials_file).write_text(
                creds_json, encoding="utf-8"
            )
            logging.info("Файл ключа Google создан из GOOGLE_CREDENTIALS_JSON.")
        except OSError:
            logging.exception("Не удалось записать файл ключа Google")


def build_sheets(config) -> SheetsClient | None:
    """Подключает Google Sheets (этап 7). None, если не настроено."""
    if not config.sheet_ids and not config.expenses_sheet_id and not any(
        config.mgmt_sheet_ids.values()
    ):
        logging.warning(
            "Не задан ни один GOOGLE_SHEET_* — раздел «Передать данные» недоступен."
        )
        return None
    _ensure_google_credentials_file(config)
    if not os.path.exists(config.google_credentials_file):
        logging.warning(
            "Файл %s не найден — раздел «Передать данные» недоступен.",
            config.google_credentials_file,
        )
        return None
    try:
        client = SheetsClient(config.google_credentials_file)
        logging.info("Google Sheets подключены (%d табл.).", len(config.sheet_ids))
        return client
    except Exception:  # noqa: BLE001
        logging.exception("Не удалось подключить Google Sheets")
        return None


def build_knowledge(config, billing: BillingMonitor) -> KnowledgeService:
    """Собирает сервис знаний: индекс, модель поиска и клиент Claude (этапы 3–5).

    Любой элемент может быть None, если что-то ещё не готово — бот всё равно
    запустится (меню работает), а недоступные разделы вежливо об этом скажут.
    """
    index = embedder = answerer = None
    try:
        index = SearchIndex.load()
        embedder = Embedder()
        logging.info("Поисковый индекс загружен: %d кусков.", len(index.chunks))
    except FileNotFoundError:
        logging.warning("Индекс не найден.")

    if config.anthropic_api_key:
        answerer = ClaudeAnswerer(
            config.anthropic_api_key, config.anthropic_model, billing=billing
        )
        logging.info("Claude подключён (модель %s).", config.anthropic_model)
    else:
        logging.warning("ANTHROPIC_API_KEY не задан — ответы Claude недоступны.")

    service = KnowledgeService(config, index, embedder, answerer)

    # На хостинге индекса ещё нет — строим сами из Notion при первом запуске.
    if service.index is None and config.notion_token:
        logging.info("Строю поисковый индекс из Notion при старте (это займёт минуту)…")
        try:
            service.refresh()
        except Exception:  # noqa: BLE001
            logging.exception("Не удалось построить индекс при старте")

    return service


async def auto_refresh_loop(knowledge: KnowledgeService, interval_min: int) -> None:
    """Периодически перечитывает Notion (этап 5, «обновление по расписанию»)."""
    while True:
        await asyncio.sleep(interval_min * 60)
        try:
            res = await asyncio.to_thread(knowledge.refresh)
            logging.info(
                "Автообновление базы: %d страниц (+%d/~%d/-%d).",
                res.pages, res.added, res.updated, res.removed,
            )
        except Exception:  # noqa: BLE001
            logging.exception("Ошибка автообновления базы")


async def money_watch_loop(billing: BillingMonitor) -> None:
    """Раз в час проверяет, не пора ли напомнить про оплату хостинга."""
    while True:
        try:
            await billing.check_hosting_reminder()
        except Exception:  # noqa: BLE001
            logging.exception("Ошибка проверки напоминания об оплате")
        await asyncio.sleep(60 * 60)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    config = load_config()
    billing = BillingMonitor(
        low_balance_usd=config.claude_low_balance_usd,
        hosting_day=config.hosting_reminder_day,
        hosting_note=config.hosting_monthly_cost,
    )
    knowledge = build_knowledge(config, billing)
    sheets = build_sheets(config)
    transcriber = Transcriber()  # модель речи грузится лениво, при первом голосовом
    users = UserRegistry()
    from app import keyboards

    keyboards.set_mgmt_ids(config.mgmt_ids)
    keyboards.set_wa_ids(config.wa_monitor_ids)
    from app.digest import RECIPIENTS as DIGEST_RECIPIENTS

    keyboards.set_digest_ids(r.user_id for r in DIGEST_RECIPIENTS)
    from app.asana_assistant import MANAGERS as ASANA_MANAGERS, PEOPLE as ASANA_PEOPLE

    keyboards.set_scenario_ids(config.scenario_ids)
    keyboards.set_asana_ids([p.tg_id for p in ASANA_PEOPLE if p.tg_id] + list(ASANA_MANAGERS))
    expense_store = ExpenseStore()
    logging.info("Реестр пользователей: %d чел.", users.count())

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    # Запоминаем каждого, кто пишет боту (для рассылок).
    dp.update.outer_middleware(RegisterUserMiddleware(users))
    dp.include_router(setup_routers())

    # Уведомления о деньгах уходят админу в личку.
    if config.admin_id:
        billing.notify = lambda text: bot.send_message(
            config.admin_id, text, disable_web_page_preview=True
        )
        asyncio.create_task(money_watch_loop(billing))
    else:
        logging.warning("ADMIN_ID не задан — уведомления о деньгах отключены.")

    # План/факт расходов: напоминания комплектаторам и ПМ по расписанию.
    asyncio.create_task(reminders_loop(bot, config, users, expense_store, sheets))
    # Компенсация расходов: напоминания 15 числа и в последний день месяца.
    asyncio.create_task(reimburse_loop(bot, config, users))
    # Транскрипты встреч (tl;dv): уведомления организаторам раз в 5 минут.
    asyncio.create_task(meetings_loop(bot, config, users, sheets))
    # WhatsApp-мониторинг: раз в 10 минут проверка сессии (уведомления — админу).
    asyncio.create_task(wa_health_loop(bot, config))
    # Утренний дайджест руководителей (Александр, Николай — 08:30 Дубай; Иван — 11:00 Нью-Йорк).
    asyncio.create_task(digest_loop(bot, config, sheets, knowledge))

    me = await bot.get_me()
    logging.info("Бот запущен: @%s. Напишите ему /start в Telegram.", me.username)

    # Автообновление базы по расписанию (0 в .env — выключено).
    if config.refresh_interval_min > 0 and config.notion_token:
        asyncio.create_task(auto_refresh_loop(knowledge, config.refresh_interval_min))
        logging.info("Автообновление базы каждые %d мин.", config.refresh_interval_min)

    # Сбрасываем возможный старый вебхук и накопившиеся апдейты.
    await bot.delete_webhook(drop_pending_updates=True)

    # Зависимости прокидываются во все обработчики по имени аргумента.
    await dp.start_polling(
        bot,
        config=config,
        knowledge=knowledge,
        users=users,
        sheets=sheets,
        transcriber=transcriber,
        billing=billing,
        expense_store=expense_store,
        mgmt_cache=SheetCache(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("\nБот остановлен.")
