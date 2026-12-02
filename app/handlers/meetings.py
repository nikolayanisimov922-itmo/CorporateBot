"""Уведомления о готовых транскриптах встреч: фоновая проверка раз в 5 минут.

Логика (см. app/meetings.py):
  1. Строки листа «Все встречи» с пустой колонкой H.
  2. Колонка E = «Не руководители» → уведомление Николаю (админу).
     Иначе email из D → лист «Сотрудники» (колонка B, без учёта регистра) → Telegram ID (D).
  3. Отправили → в H дата и время (Дубай). Сотрудник не найден / пустой Telegram ID →
     в H «нет Telegram ID». Сотрудник не нажал /start → в H «не доставлено…», текст — админу.
  4. Пустая ссылка на транскрипт (G) → строку пока не трогаем (Apps Script ещё пишет).
  Первый запуск для таблицы: всем строкам с пустой H ставим «до запуска бота» — старые
  встречи пачкой не рассылаем.

Команды админа: /meet_status — что в очереди и у кого нет Telegram ID;
/meet_test — последняя встреча в виде уведомления, только админу, без отметки.
"""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message

from app.meetings import (
    EMPLOYEES_WS,
    MARK_BEFORE_START,
    MARK_NO_TG,
    MARK_NOT_DELIVERED,
    MEETINGS_WS,
    Meeting,
    MeetingStore,
    build_message,
    parse_employees,
    parse_meetings,
    resolve_tg,
    sent_stamp,
)
from app.notify import alert_admin
from app.users import UserRegistry
from config import Config

router = Router()

INTERVAL = 5 * 60
_store: MeetingStore | None = None


def store() -> MeetingStore:
    global _store
    if _store is None:
        _store = MeetingStore()
    return _store


# --- работа с таблицей (блокирующие функции — через asyncio.to_thread) -------------

def _read(sheets, sheet_id: str) -> tuple[list[list], list[list]]:
    ss = sheets.spreadsheet(sheet_id)
    resp = ss.values_batch_get(
        ranges=[f"'{MEETINGS_WS}'!A:H", f"'{EMPLOYEES_WS}'!A:D"],
        params={"valueRenderOption": "FORMATTED_VALUE"},
    )
    vr = resp.get("valueRanges", [])
    return (vr[0].get("values", []) if vr else []), (vr[1].get("values", []) if len(vr) > 1 else [])


def _write_marks(sheets, sheet_id: str, marks: dict[str, str]) -> int:
    """Ставит отметки в H. Строку ищем заново по Meeting ID (вдруг строки сдвинули)."""
    if not marks:
        return 0
    ss = sheets.spreadsheet(sheet_id)
    ws = ss.worksheet(MEETINGS_WS)
    ids = ws.col_values(1)
    updates = []
    for i, mid in enumerate(ids, start=1):
        mid = str(mid).strip()
        if i > 1 and mid in marks:
            updates.append({"range": f"H{i}", "values": [[marks[mid]]]})
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    return len(updates)


# --- одна проверка ---------------------------------------------------------------------

async def _deliver(bot, config: Config, users: UserRegistry, m: Meeting, employees: dict) -> str | None:
    """Отправляет уведомление. Возвращает отметку для H или None (повторить позже)."""
    if m.for_nikolay:
        uid, name, note = config.admin_id or None, "Николай", True
    else:
        name, raw = employees.get(m.email.casefold(), ("", ""))
        uid, note = resolve_tg(raw, users), False
    if not uid:
        return MARK_NO_TG
    text = build_message(m, organizer_note=note)
    try:
        await bot.send_message(uid, text, parse_mode=None, disable_web_page_preview=True)
        return sent_stamp()
    except TelegramForbiddenError:
        # Сотрудник не нажал /start (или заблокировал бота) — не теряем: текст админу.
        await alert_admin(
            bot, config,
            f"⚠️ <b>Транскрипт встречи не доставлен</b>: {html.escape(name or m.email)} "
            "не нажал(а) /start в боте. Вот уведомление целиком 👇",
            text,
        )
        return MARK_NOT_DELIVERED
    except TelegramBadRequest as err:
        if "chat not found" in str(err).lower():
            await alert_admin(
                bot, config,
                f"⚠️ <b>Транскрипт встречи не доставлен</b>: неверный Telegram ID у "
                f"{html.escape(name or m.email)}. Вот уведомление целиком 👇",
                text,
            )
            return MARK_NOT_DELIVERED
        logging.exception("Встречи: Telegram отклонил сообщение %s", m.meeting_id)
        return None
    except Exception:  # noqa: BLE001 — сеть и т.п.: попробуем в следующий раз
        logging.exception("Встречи: не удалось отправить уведомление %s", m.meeting_id)
        return None


async def check_once(bot, config: Config, users: UserRegistry, sheets) -> dict:
    """Одна проверка таблицы. Возвращает счётчики (для логов и тестов)."""
    sheet_id = config.meetings_sheet_id
    stats = {"sent": 0, "no_tg": 0, "failed": 0, "waiting_link": 0, "init": 0}
    if not sheet_id or sheets is None:
        return stats
    rows, emp_rows = await asyncio.to_thread(_read, sheets, sheet_id)
    meetings = [m for m in parse_meetings(rows) if not m.sent]
    st = store()

    if not st.initialized(sheet_id):
        marks = {m.meeting_id: MARK_BEFORE_START for m in meetings}
        n = await asyncio.to_thread(_write_marks, sheets, sheet_id, marks)
        st.mark_initialized(sheet_id)
        stats["init"] = n
        await alert_admin(
            bot, config,
            f"🎧 Уведомления о транскриптах встреч включены. Старые встречи ({n}) отмечены "
            f"«{MARK_BEFORE_START}» и рассылаться не будут. Новые — раз в 5 минут.",
        )
        return stats

    employees = parse_employees(emp_rows)
    marks: dict[str, str] = {}
    for m in meetings:
        done = st.sent_mark(m.meeting_id)
        if done:  # уже отправляли, но отметка в таблицу не записалась — дописываем
            marks[m.meeting_id] = done
            continue
        if not m.link:
            stats["waiting_link"] += 1
            continue
        mark = await _deliver(bot, config, users, m, employees)
        if mark is None:
            stats["failed"] += 1
            continue
        st.remember(m.meeting_id, mark)
        marks[m.meeting_id] = mark
        stats["no_tg" if mark == MARK_NO_TG else "sent"] += 1
        await asyncio.sleep(0.1)
    await asyncio.to_thread(_write_marks, sheets, sheet_id, marks)
    if stats["no_tg"]:
        await alert_admin(
            bot, config,
            f"ℹ️ Транскрипты встреч: {stats['no_tg']} шт. без получателя (нет Telegram ID в листе "
            "«Сотрудники») — отмечены «нет Telegram ID». Подробнее: /meet_status",
        )
    return stats


async def meetings_loop(bot, config: Config, users: UserRegistry, sheets) -> None:
    """Раз в 5 минут проверяет таблицу встреч. Об ошибке доступа пишет админу раз в сутки."""
    if not config.meetings_sheet_id:
        logging.info("Встречи: MEETINGS_SHEET_ID не задан — уведомления о транскриптах выключены.")
        return
    last_alert = 0.0
    loop = asyncio.get_running_loop()
    await asyncio.sleep(60)  # даём боту спокойно стартовать
    while True:
        try:
            stats = await check_once(bot, config, users, sheets)
            if any(stats.values()):
                logging.info("Встречи: %s", stats)
        except Exception as err:  # noqa: BLE001
            logging.exception("Встречи: ошибка проверки таблицы")
            if loop.time() - last_alert > 24 * 3600:
                last_alert = loop.time()
                why = sheets.explain_error(err) if sheets else str(err)
                await alert_admin(
                    bot, config,
                    f"⚠️ Транскрипты встреч: не удалось прочитать/записать таблицу.\n"
                    f"Причина: {html.escape(why)}",
                )
        await asyncio.sleep(INTERVAL)


# --- команды админа ------------------------------------------------------------------

@router.message(Command("meet_status"))
async def meet_status(message: Message, config: Config, users: UserRegistry, sheets) -> None:
    if not config.is_admin(message.from_user.id):
        return
    if not config.meetings_sheet_id or sheets is None:
        await message.answer("⚪ Таблица встреч не подключена: нет MEETINGS_SHEET_ID в .env.")
        return
    try:
        rows, emp_rows = await asyncio.to_thread(_read, sheets, config.meetings_sheet_id)
    except Exception as err:  # noqa: BLE001
        await message.answer("❌ Не удалось прочитать таблицу: " + html.escape(sheets.explain_error(err)))
        return
    ms = parse_meetings(rows)
    pending = [m for m in ms if not m.sent]
    no_link = [m for m in pending if not m.link]
    emp = parse_employees(emp_rows)
    lines = [
        "🎧 <b>Транскрипты встреч</b>",
        f"Всего встреч: {len(ms)} · ждут отправки: {len(pending) - len(no_link)} · "
        f"ждут ссылку на транскрипт: {len(no_link)}",
        f"Отмечено «{MARK_NO_TG}»: {sum(1 for m in ms if m.sent == MARK_NO_TG)} · "
        f"«{MARK_NOT_DELIVERED}»: {sum(1 for m in ms if m.sent == MARK_NOT_DELIVERED)}",
        "",
        "<b>Сотрудники</b>",
    ]
    for email, (name, raw) in emp.items():
        uid = resolve_tg(raw, users)
        mark = "✅" if uid else ("⚠️ ник не найден среди пользователей бота" if raw else "❌ нет Telegram ID")
        lines.append(f"• {html.escape(name or '—')} ({html.escape(email)}): {mark}")
    if not store().initialized(config.meetings_sheet_id):
        lines += ["", "ℹ️ Первая проверка ещё не прошла (старые встречи пока не отмечены)."]
    await message.answer("\n".join(lines)[:4000])


@router.message(Command("meet_test"))
async def meet_test(message: Message, config: Config, sheets) -> None:
    """Последняя встреча из таблицы в виде уведомления — только админу, без отметки в H."""
    if not config.is_admin(message.from_user.id):
        return
    if not config.meetings_sheet_id or sheets is None:
        await message.answer("⚪ Таблица встреч не подключена: нет MEETINGS_SHEET_ID в .env.")
        return
    try:
        rows, _ = await asyncio.to_thread(_read, sheets, config.meetings_sheet_id)
    except Exception as err:  # noqa: BLE001
        await message.answer("❌ Не удалось прочитать таблицу: " + html.escape(sheets.explain_error(err)))
        return
    ms = [m for m in parse_meetings(rows) if m.link]
    if not ms:
        await message.answer("В листе «Все встречи» пока нет встреч со ссылкой на транскрипт.")
        return
    await message.answer("🧪 ТЕСТ — так выглядит уведомление (в таблице ничего не отмечено):")
    await message.answer(build_message(ms[-1], organizer_note=ms[-1].for_nikolay), parse_mode=None,
                         disable_web_page_preview=True)
