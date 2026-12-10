"""Утренний дайджест руководителей: расписание и тестовая команда админа.

/digest_test [alexander|nikolay|ivan] — собрать дайджест (по умолчанию всех троих)
и прислать ТОЛЬКО админу. Если у получателя ещё нет «снимка», тест его сохраняет —
со следующего настоящего дайджеста будут видны изменения.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.digest import (
    BUILD_BEFORE,
    BY_KEY,
    LATE_LIMIT,
    NAMES_DAT,
    RECIPIENTS,
    UTC,
    DigestStore,
    build,
    commit,
    send_time,
    slots,
)
import html

from app.notify import alert_admin
from app.wa_monitor import strip_html

router = Router()
_store: DigestStore | None = None
_test_running = False


def store() -> DigestStore:
    global _store
    if _store is None:
        _store = DigestStore()
    return _store


async def _send(bot, chat_id: int, messages: list[str]) -> None:
    for m in messages:
        try:
            await bot.send_message(chat_id, m, disable_web_page_preview=True)
        except TelegramBadRequest as err:
            if "parse" not in str(err).lower() and "entit" not in str(err).lower():
                raise
            logging.warning("Дайджест: Telegram не принял разметку — отправляю без неё")
            await bot.send_message(chat_id, strip_html(m), parse_mode=None, disable_web_page_preview=True)


@router.message(Command("digest_test"))
async def digest_test(message: Message, command: CommandObject, config, sheets, knowledge) -> None:
    global _test_running
    if not config.is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower()
    if arg and arg not in BY_KEY:
        await message.answer("Формат: /digest_test, /digest_test alexander, /digest_test nikolay или /digest_test ivan")
        return
    if _test_running:
        await message.answer("⏳ Тестовый дайджест уже собирается — дождитесь его.")
        return
    who = [BY_KEY[arg]] if arg else list(RECIPIENTS)
    _test_running = True
    await message.answer(
        "🧪 Собираю тестовый дайджест (" + ", ".join(NAMES_DAT[r.key] for r in who)
        + "). Это займёт 3–5 минут — придёт только вам."
    )

    async def run() -> None:
        global _test_running
        try:
            now = dt.datetime.now(UTC)
            for b in await build(who, config, sheets, knowledge.answerer, store(), now):
                await message.bot.send_message(
                    message.chat.id, f"🧪 <b>ТЕСТ — дайджест для {NAMES_DAT[b.recipient.key]}</b>"
                )
                await _send(message.bot, message.chat.id, b.messages)
                commit(store(), b, now, sent=False)
        except Exception as err:  # noqa: BLE001
            logging.exception("Дайджест: тест упал")
            await message.answer(f"❌ Тестовый дайджест не собрался: {type(err).__name__}: {err}"[:500])
        finally:
            _test_running = False

    asyncio.create_task(run())


async def digest_loop(bot, config, sheets, knowledge) -> None:
    """Каждые 30 секунд: не пора ли собирать/отправлять дайджест какого-то времени."""
    st = store()
    while True:
        try:
            now = dt.datetime.now(UTC)
            for slot, recipients in slots().items():
                r0 = recipients[0]
                local = now.astimezone(ZoneInfo(r0.tz))
                day = local.date()
                at = send_time(r0, day)
                if (
                    day.weekday() == 6  # воскресенье — выходной
                    or day < config.digest_start
                    or st.data["slots"].get(slot) == day.isoformat()
                    or not (at - BUILD_BEFORE <= now < at + LATE_LIMIT)
                ):
                    continue
                st.data["slots"][slot] = day.isoformat()  # отмечаем заранее — без дублей
                st.save()
                asyncio.create_task(_run_slot(bot, config, sheets, knowledge, recipients, at))
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: ошибка расписания")
        await asyncio.sleep(30)


async def _run_slot(bot, config, sheets, knowledge, recipients, at: dt.datetime) -> None:
    st = store()
    try:
        built = await build(recipients, config, sheets, knowledge.answerer, st)
        wait = (at - dt.datetime.now(UTC)).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait)
        for b in built:
            try:
                await _send(bot, b.recipient.user_id, b.messages)
                commit(st, b, dt.datetime.now(UTC), sent=True)
                logging.info("Дайджест отправлен: %s (%d сообщ.)", b.recipient.key, len(b.messages))
            except Exception as err:  # noqa: BLE001
                logging.exception("Дайджест: не доставлен %s", b.recipient.key)
                await alert_admin(bot, config, f"⚠️ Дайджест для {NAMES_DAT[b.recipient.key]} не доставлен: "
                                               f"{type(err).__name__}")
    except Exception as err:  # noqa: BLE001
        logging.exception("Дайджест: сборка упала")
        await alert_admin(bot, config, html.escape(f"⚠️ Утренний дайджест не собрался: {type(err).__name__}: {err}"[:500]))
