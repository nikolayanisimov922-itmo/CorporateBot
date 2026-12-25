"""❓ Вопросы по встречам (ТЗ, раздел 10) и разбор обычного текста.

В ИИ попадают только встречи, где руководитель был участником (выборка из базы по почте).
Общий режим: ИИ выбирает по summary до 5 встреч за 21 день, затем отвечает по их
транскриптам. Режим одной встречи: вопросы только по ней до «Завершить» или 30 минут тишины.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from app.asana_assistant import detect_lang
from meetbot.access import IsManager
from meetbot.config import Manager
from meetbot.db import MeetingRow, utcnow
from meetbot.handlers.common import DAYS_SEARCH, btn, get_meeting, kb, meeting_picker, send_long
from meetbot.services import Services
from meetbot.textutil import short_date

log = logging.getLogger(__name__)
QA_TIMEOUT = dt.timedelta(minutes=30)
MAX_MEETINGS = 5
NOTHING = {"ru": "Во встречах за 3 недели этого не обсуждали.",
           "en": "This wasn't discussed in your meetings over the last 3 weeks."}


def candidates(svc: Services, mgr: Manager) -> list[dict]:
    ms = svc.db.meetings_for(mgr.access_emails, since=utcnow() - dt.timedelta(days=DAYS_SEARCH))
    return [{"id": m.id, "title": m.title, "date": short_date(m.start), "summary": m.summary or ""} for m in ms]


def _for_ai(m: MeetingRow) -> dict:
    return {"title": m.title, "date": short_date(m.start), "summary": m.summary or "", "transcript": m.transcript}


async def _ai_down(message: Message, svc: Services, err: Exception) -> None:
    log.exception("Claude: ответ на вопрос")
    if svc.health:
        await svc.health.fail("Claude", err)
    await message.answer("Не получилось ответить: сервис ИИ сейчас недоступен. Попробуйте чуть позже.")


async def answer_question(message: Message, svc: Services, mgr: Manager, text: str) -> None:
    lang = detect_lang(text)
    history = svc.db.dialog(mgr.tg_id)
    cands = candidates(svc, mgr)
    if not cands:
        await message.answer(NOTHING[lang])
        return
    await message.answer("⏳ Ищу по встречам…" if lang == "ru" else "⏳ Searching your meetings…")
    try:
        pick = await svc.ai.pick_meetings(text, cands, MAX_MEETINGS, history)
        meetings = [m for m in (get_meeting(svc, mgr, i, with_transcript=True) for i in pick["ids"][:MAX_MEETINGS]) if m]
        if not meetings:
            reply = NOTHING[lang]
        else:
            reply = await svc.ai.answer(text, [_for_ai(m) for m in meetings], history, lang)
    except Exception as err:  # noqa: BLE001
        await _ai_down(message, svc, err)
        return
    svc.db.add_dialog(mgr.tg_id, "user", text)
    svc.db.add_dialog(mgr.tg_id, "assistant", reply)
    await send_long(message, reply, parse_mode=None, disable_web_page_preview=True)


async def answer_in_meeting(message: Message, svc: Services, mgr: Manager, mid: str, text: str) -> None:
    lang = detect_lang(text)
    m = get_meeting(svc, mgr, mid, with_transcript=True)
    if m is None:
        svc.qa_mode.pop(mgr.tg_id, None)
        await message.answer("Встреча не найдена.")
        return
    history = svc.db.dialog(mgr.tg_id)
    try:
        reply = await svc.ai.answer(text, [_for_ai(m)], history, lang)
    except Exception as err:  # noqa: BLE001
        await _ai_down(message, svc, err)
        return
    svc.db.add_dialog(mgr.tg_id, "user", text)
    svc.db.add_dialog(mgr.tg_id, "assistant", reply)
    await send_long(message, reply, parse_mode=None, disable_web_page_preview=True)
    await message.answer("Можно спросить ещё по этой встрече.", reply_markup=end_kb())


def end_kb():
    return kb([[btn("⏹ Завершить вопросы по встрече", "q:end")]])


async def open_qa(message: Message, svc: Services, mgr: Manager) -> None:
    text, markup = meeting_picker(svc, mgr, "q:m", weeks=3)
    await message.answer("❓ Вопрос по встрече.\n" + text + "\n\nИли просто напишите вопрос — "
                         "поищу по всем вашим встречам за 3 недели.", reply_markup=markup)


async def cb_meeting(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    mid = cb.data.split(":", 2)[2]
    m = get_meeting(svc, manager, mid)
    if m is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    svc.editing.pop(manager.tg_id, None)
    svc.qa_mode[manager.tg_id] = (mid, utcnow())
    svc.db.clear_dialog(manager.tg_id)
    await cb.message.answer(f"Задавайте вопросы по встрече «{html.escape(m.title)}» {short_date(m.start)}.",
                            reply_markup=end_kb())


async def cb_end(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    svc.qa_mode.pop(manager.tg_id, None)
    await cb.answer("Готово")
    await cb.message.answer("Вопросы по встрече завершены. Можно задать вопрос по всем встречам.")


# --- любой текст -------------------------------------------------------------------------------------

async def route_text(message: Message, svc: Services, mgr: Manager) -> None:
    """Текст, который не кнопка меню: правка задачи → вопрос по одной встрече → разбор ИИ."""
    from meetbot.handlers import check, tasks

    text = (message.text or "").strip()
    if not text:
        return
    if svc.ai is None:
        await message.answer("ИИ не подключён (нет ANTHROPIC_API_KEY) — пользуйтесь кнопками меню.")
        return
    if mgr.tg_id in svc.editing:
        await tasks.apply_edit(message, svc, mgr, text)
        return
    mode = svc.qa_mode.get(mgr.tg_id)
    if mode:
        mid, last = mode
        if utcnow() - last <= QA_TIMEOUT:
            svc.qa_mode[mgr.tg_id] = (mid, utcnow())
            await answer_in_meeting(message, svc, mgr, mid, text)
            return
        svc.qa_mode.pop(mgr.tg_id, None)
    try:
        intent = (await svc.ai.classify(text, svc.db.dialog(mgr.tg_id)))["intent"]
    except Exception as err:  # noqa: BLE001
        await _ai_down(message, svc, err)
        return
    if intent == "tasks":
        await tasks.from_text(message, svc, mgr, text)
    elif intent == "check":
        await check_from_text(message, svc, mgr, text)
    elif intent == "recent":
        await check.recent(message, svc, mgr)
    else:
        await answer_question(message, svc, mgr, text)


async def check_from_text(message: Message, svc: Services, mgr: Manager, text: str) -> None:
    """«Что с договорённостями с планёрки продаж»."""
    from meetbot.handlers.check import report

    cands = candidates(svc, mgr)
    if not cands:
        await message.answer("За последние 3 недели встреч нет.")
        return
    pick = await svc.ai.pick_meetings(text, cands, 1)
    if len(pick["ids"]) == 1 and not pick["unclear"]:
        await report(message, svc, mgr, pick["ids"][0])
        return
    ids = pick["ids"] or [c["id"] for c in cands[:5]]
    rows = []
    for mid in ids[:5]:
        m = get_meeting(svc, mgr, mid)
        if m:
            rows.append([btn(f"{m.title[:40]} {short_date(m.start)}", f"c:m:{mid}")])
    await message.answer("Уточните, по какой встрече проверить договорённости:", reply_markup=kb(rows))


def build_router() -> Router:
    r = Router()
    r.callback_query.filter(IsManager())
    r.callback_query.register(cb_meeting, F.data.startswith("q:m:"))
    r.callback_query.register(cb_end, F.data == "q:end")
    return r
