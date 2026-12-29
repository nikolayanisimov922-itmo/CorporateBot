"""Админ: /amo_check — что бот видит в amoCRM (только чтение). Отчёт + файл со структурой."""
from __future__ import annotations

import html
import json
import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message

from app.amocrm import AmoClient, AmoError, render_survey, survey
from app.wa_monitor import split_lines

router = Router()


@router.message(Command("amo_check"))
async def amo_check(message: Message, config) -> None:
    if not config.is_admin(message.from_user.id):
        return
    if not config.amocrm_token:
        await message.answer("⚪ Нет AMOCRM_TOKEN в .env — сначала впишите долгосрочный токен amoCRM.")
        return
    await message.answer("🔎 Смотрю amoCRM (только чтение), это займёт до минуты…")
    try:
        async with AmoClient(config.amocrm_domain, config.amocrm_token) as api:
            s = await survey(api)
    except AmoError as err:
        await message.answer("❌ " + html.escape(str(err)))
        return
    except Exception as err:  # noqa: BLE001
        logging.exception("amo_check")
        await message.answer("❌ " + html.escape(f"{type(err).__name__}: {err}"[:400]))
        return
    for part in split_lines(render_survey(s)):
        await message.answer(part, disable_web_page_preview=True)
    data = json.dumps(s, ensure_ascii=False, indent=1, default=str).encode("utf-8")
    await message.answer_document(BufferedInputFile(data, "amo_structure.json"),
                                  caption="Структура amoCRM — перешлите этот файл в чат с Claude.")


@router.message(Command("sales_demo"))
async def sales_demo(message: Message, config) -> None:
    """Пример раздела «Продажи» на выдуманных данных."""
    if not config.is_admin(message.from_user.id):
        return
    from app.sales_demo import build

    for part in split_lines(build()):
        await message.answer(part, disable_web_page_preview=True)
