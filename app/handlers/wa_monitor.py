"""Раздел «📊 Анализ чатов WhatsApp» (сервис wa-collector на Mac mini).

Кнопка в главном меню — только для WA_MONITOR_ALLOWED_IDS и админа.
Период: «С моего прошлого запуска» / «За 3 суток» / «За 7 суток» → сразу ответ
«Анализирую…» → фоновый вызов /analyze (до 5 мин, бот при этом не блокируется)
→ отчёт частями до 4000 символов. /wa_full — 72 часа с пересчётом (force=true).
Раз в 10 минут — /health; сессия WhatsApp отвалилась → сообщение админу
(не чаще раза в час), восстановилась → один раз «✅ восстановлена».
"""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import keyboards as kb
from app.expenses import now_dubai
from app.wa_monitor import (
    DEFAULT_HOURS,
    WaMonitorError,
    WaStore,
    analyze,
    health,
    hours_since,
    render_report,
    session_ok,
    split_lines,
    strip_html,
)
from config import Config

router = Router()

CB = "wa"
HEALTH_EVERY = 10 * 60
ALERT_REPEAT = 60 * 60
START_DELAY = 90  # даём боту и сервису спокойно стартовать

TXT_WORKING = "Анализирую чаты WhatsApp за выбранный период, это займёт до 2 минут…"
TXT_DOWN = "Сервис анализа WhatsApp недоступен. Обратитесь к Николаю @Nikolay_ioio"
TXT_NO_ACCESS = "⛔ У вас нет доступа к анализу чатов WhatsApp."
TXT_BUSY = "⏳ Ваш предыдущий отчёт ещё готовится — дождитесь его, пожалуйста."
TXT_SESSION_DOWN = "⚠️ WhatsApp-сессия мониторинга отключена. Нужно открыть панель WAHA и заново привязать аккаунт по QR"
TXT_SESSION_UP = "✅ WhatsApp-сессия восстановлена"

_store: WaStore | None = None
_running: set[int] = set()  # кто сейчас ждёт отчёт (повторный запуск не даём)


def store() -> WaStore:
    global _store
    if _store is None:
        _store = WaStore()
    return _store


def _periods() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🕒 С моего прошлого запуска", callback_data=f"{CB}:since")],
        [InlineKeyboardButton(text="📅 За 3 суток", callback_data=f"{CB}:72")],
        [InlineKeyboardButton(text="🗓 За 7 суток", callback_data=f"{CB}:168")],
    ])


@router.message(F.text == kb.BTN_WA)
async def open_section(message: Message, config: Config) -> None:
    if not config.is_wa_monitor(message.from_user.id):
        await message.answer(TXT_NO_ACCESS)
        return
    last = store().last(message.from_user.id)
    since = f"\nВаш прошлый отчёт: {last:%d.%m %H:%M} (Дубай)." if last else ""
    await message.answer(
        "📊 <b>Анализ чатов WhatsApp</b>\n\nЗа какой период проверить проектные чаты?" + since,
        reply_markup=_periods(),
    )


@router.callback_query(F.data.startswith(f"{CB}:"))
async def choose_period(callback: CallbackQuery, config: Config) -> None:
    uid = callback.from_user.id
    if not config.is_wa_monitor(uid):
        await callback.answer(TXT_NO_ACCESS, show_alert=True)
        return
    choice = callback.data.split(":", 1)[1]
    if choice == "since":
        hours = hours_since(store().last(uid), now_dubai())
    elif choice in ("72", "168"):
        hours = int(choice)
    else:
        await callback.answer()
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await _start(callback.message, uid, config, hours, force=False)


@router.message(Command("wa_full"))
async def wa_full(message: Message, config: Config) -> None:
    if not config.is_wa_monitor(message.from_user.id):
        await message.answer(TXT_NO_ACCESS)
        return
    await _start(message, message.from_user.id, config, DEFAULT_HOURS, force=True)


async def _start(message: Message, uid: int, config: Config, hours: int, force: bool) -> None:
    if uid in _running:
        await message.answer(TXT_BUSY)
        return
    _running.add(uid)
    await message.answer(TXT_WORKING)
    # Отдельная задача: обработчик сразу освобождается, бот отвечает остальным.
    asyncio.create_task(_run(message.bot, message.chat.id, uid, config, hours, force))


async def _run(bot, chat_id: int, uid: int, config: Config, hours: int, force: bool) -> None:
    try:
        try:
            data = await analyze(config.wa_monitor_url, hours, force=force)
        except WaMonitorError as err:
            logging.error("WhatsApp-анализ: сервис недоступен или ошибка: %s", err)
            await bot.send_message(chat_id, TXT_DOWN, parse_mode=None)
            return
        report = (data.get("report") or "").strip() or "✅ Проблемных чатов за этот период не найдено."
        head = f"📊 <b>Анализ чатов WhatsApp</b> · за {hours} ч" + (" · пересчёт" if force else "")
        checked = data.get("checked")
        if checked is not None:
            head += f"\nПроверено чатов: {html.escape(str(checked))}"
        await _send_report(bot, chat_id, head + "\n\n" + render_report(report))
        store().set_last(uid)
    except Exception:  # noqa: BLE001
        logging.exception("WhatsApp-анализ: ошибка при отправке отчёта")
        try:
            await bot.send_message(chat_id, TXT_DOWN, parse_mode=None)
        except Exception:  # noqa: BLE001
            pass
    finally:
        _running.discard(uid)


async def _send_report(bot, chat_id: int, text: str) -> None:
    """Частями по ≤4000 символов по границам строк; не принял HTML — шлём без разметки."""
    for part in split_lines(text):
        try:
            await bot.send_message(chat_id, part, disable_web_page_preview=True)
        except TelegramBadRequest as err:
            if "parse" not in str(err).lower() and "entit" not in str(err).lower():
                raise
            logging.warning("WhatsApp-анализ: Telegram не принял разметку, шлю обычным текстом")
            for plain in split_lines(strip_html(part)):
                await bot.send_message(chat_id, plain, parse_mode=None, disable_web_page_preview=True)


# --- фоновая проверка сессии ---------------------------------------------------------

async def health_loop(bot, config: Config) -> None:
    """Раз в 10 минут /health. Уведомления — только админу."""
    if not config.wa_monitor_url or not config.admin_id:
        return
    loop = asyncio.get_running_loop()
    down_since_alert: float | None = None  # когда последний раз писали «отключена»
    await asyncio.sleep(START_DELAY)
    while True:
        ok = False
        try:
            ok = session_ok(await health(config.wa_monitor_url))
        except WaMonitorError as err:
            logging.warning("WhatsApp-мониторинг: /health не отвечает: %s", err)
        except Exception:  # noqa: BLE001
            logging.exception("WhatsApp-мониторинг: ошибка проверки /health")
        try:
            if not ok:
                if down_since_alert is None or loop.time() - down_since_alert >= ALERT_REPEAT:
                    await bot.send_message(config.admin_id, TXT_SESSION_DOWN, parse_mode=None)
                    down_since_alert = loop.time()
            elif down_since_alert is not None:
                await bot.send_message(config.admin_id, TXT_SESSION_UP, parse_mode=None)
                down_since_alert = None
        except Exception:  # noqa: BLE001
            logging.exception("WhatsApp-мониторинг: не удалось отправить уведомление админу")
        await asyncio.sleep(HEALTH_EVERY)
