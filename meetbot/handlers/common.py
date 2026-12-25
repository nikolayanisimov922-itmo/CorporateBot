"""Общее для разделов: выбор встречи кнопками, проверка доступа, отправка длинных текстов."""
from __future__ import annotations

import datetime as dt

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from meetbot.config import Manager
from meetbot.db import MeetingRow, utcnow
from meetbot.services import Services
from meetbot.textutil import short_date, split_text
from meetbot.timeutil import DUBAI

DAYS_SEARCH = 21  # вопросы и поиск — за 3 недели


def week_start(now: dt.datetime) -> dt.datetime:
    d = now.astimezone(DUBAI)
    monday = (d - dt.timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60], callback_data=data[:64])


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def meeting_label(m: MeetingRow) -> str:
    title = m.title if len(m.title) <= 40 else m.title[:39] + "…"
    return f"{title} {short_date(m.start)}"


def meeting_picker(svc: Services, mgr: Manager, prefix: str, weeks: int = 2) -> tuple[str, InlineKeyboardMarkup | None]:
    """Встречи руководителя за N недель кнопками, группами «Эта неделя», «Прошлая неделя»…"""
    now = utcnow()
    this_week = week_start(now)
    since = this_week - dt.timedelta(weeks=weeks - 1)
    meetings = svc.db.meetings_for(mgr.access_emails, since=since)
    if not meetings:
        return "За последние недели встреч нет.", None
    names = ["Эта неделя", "Прошлая неделя", "Позапрошлая неделя"]
    rows: list[list[InlineKeyboardButton]] = []
    for w in range(weeks):
        start = this_week - dt.timedelta(weeks=w)
        end = start + dt.timedelta(weeks=1)
        group = [m for m in meetings if m.start and start <= m.start < end]
        if group:
            rows.append([btn(f"— {names[w] if w < len(names) else f'{w} нед. назад'} —", "noop")])
            rows += [[btn(meeting_label(m), f"{prefix}:{m.id}")] for m in group]
    return "Выберите встречу:", kb(rows)


def get_meeting(svc: Services, mgr: Manager, mid: str, with_transcript: bool = False) -> MeetingRow | None:
    """Встреча, только если руководитель был участником (фильтр в базе, раздел 5)."""
    return svc.db.meeting_for(mid, mgr.access_emails, with_transcript)


async def send_long(message: Message, text: str, **kw) -> None:
    for part in split_text(text):
        await message.answer(part, **kw)
