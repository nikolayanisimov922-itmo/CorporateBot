"""Запуск бота встреч: python -m meetbot  (на сервере — через pm2, процесс `meetbot`)."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from meetbot.access import AccessMiddleware
from meetbot.config import MeetConfig, load_config
from meetbot.handlers import setup_routers
from meetbot.logs import setup_logging
from meetbot.services import Services

CYCLE_SEC = 5 * 60


def build_dispatcher(config: MeetConfig, svc: Services | None = None) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), config=config, svc=svc)
    dp.update.outer_middleware(AccessMiddleware(config))
    dp.include_router(setup_routers())
    return dp


def build_services(config: MeetConfig, bot: Bot) -> Services:
    from meetbot.billing import MeetBilling
    from meetbot.db import Db
    from meetbot.google_api import Google
    from meetbot.health import Health

    db = Db(config.db_path)

    async def notify_admin(text: str) -> None:
        if config.admin_id:
            await bot.send_message(config.admin_id, text, disable_web_page_preview=True)

    health = Health(db, notify_admin)
    billing = MeetBilling(on_out_of_credit=health.alert)
    ai = None
    if config.anthropic_api_key:
        from app.claude_answer import ClaudeAnswerer
        from meetbot.ai import MeetAI

        ai = MeetAI(ClaudeAnswerer(config.anthropic_api_key, "claude-sonnet-5-5", billing=billing))
    else:
        logging.warning("ANTHROPIC_API_KEY не задан — summary, договорённости и вопросы недоступны")
    corporate = None
    if config.corporate_bot_token:
        corporate = Bot(token=config.corporate_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    return Services(config=config, db=db, ai=ai, google=Google(config.google_token_file), health=health,
                    corporate_bot=corporate, billing=billing)


async def every(seconds: int, name: str, job) -> None:
    """Запускает job раз в seconds; следующий запуск — только после окончания предыдущего."""
    await asyncio.sleep(20)  # дать боту запуститься
    while True:
        try:
            await job()
        except Exception:  # noqa: BLE001
            logging.exception("Цикл %s упал", name)
        await asyncio.sleep(seconds)


async def main() -> None:
    config = load_config()
    setup_logging(config.log_path)
    bot = Bot(token=config.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    svc = build_services(config, bot)

    from meetbot.digest import PreDigest
    from meetbot.ingest import Ingestor

    ingestor = Ingestor(config, svc.db, bot, svc.health, svc.google, svc.ai)
    digest = PreDigest(svc.db, svc.google, bot, config.asana_token, config.asana_workspace, svc.health,
                       admin_id=config.admin_id)
    dp = build_dispatcher(config, svc)
    me = await bot.get_me()
    logging.info("Бот встреч запущен: @%s", me.username)
    asyncio.create_task(every(CYCLE_SEC, "встречи", ingestor.run_cycle))
    asyncio.create_task(every(CYCLE_SEC, "дайджест", digest.run))
    try:
        await dp.start_polling(bot, drop_pending_updates=True)
    finally:
        if svc.corporate_bot is not None:
            await svc.corporate_bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
