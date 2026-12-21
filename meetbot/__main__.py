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


def build_dispatcher(config: MeetConfig) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), config=config)
    dp.update.outer_middleware(AccessMiddleware(config))
    dp.include_router(setup_routers())
    return dp


async def main() -> None:
    config = load_config()
    setup_logging(config.log_path)
    bot = Bot(token=config.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher(config)
    me = await bot.get_me()
    logging.info("Бот встреч запущен: @%s", me.username)
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
