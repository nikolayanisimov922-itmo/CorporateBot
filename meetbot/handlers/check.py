"""✅ Проверить договорённости (ТЗ, раздел 9) и 🗓 Последние встречи.

Статус каждой договорённости берётся из Asana в момент запроса. Напоминание
просроченным исполнителям уходит через корпоративного бота (@IODesignbot) — только после
кнопки «Подтвердить». Сотрудник должен хоть раз нажать /start в корпоративном боте.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery, Message

from app.asana_client import AsanaClient
from app.people import ALL_BY_KEY
from meetbot import asana_ops
from meetbot.access import IsManager
from meetbot.config import Manager
from meetbot.db import Agreement, utcnow
from meetbot.handlers.common import btn, get_meeting, kb, meeting_picker, send_long
from meetbot.retry import ApiError
from meetbot.services import Services
from meetbot.textutil import fmt_dt, short_date
from meetbot.timeutil import now_dubai

log = logging.getLogger(__name__)


def _who(a: Agreement) -> str:
    p = ALL_BY_KEY.get(a.assignee_key)
    return p.name if p else (a.assignee_raw or "исполнитель не определён")


def _due(d: str) -> str:
    try:
        return dt.date.fromisoformat(d).strftime("%d.%m")
    except ValueError:
        return "срок не назначен"


async def statuses(svc: Services, agrs: list[Agreement]) -> dict[int, asana_ops.TaskState]:
    """Статусы задач из Asana сейчас (договорённости без задачи — «без задачи»)."""
    today = now_dubai().date()
    out = {a.id: asana_ops.TaskState(asana_ops.STATUS_NONE, a.due_date, "") for a in agrs}
    with_task = [a for a in agrs if a.asana_task_gid]
    if with_task:
        async with AsanaClient(svc.config.asana_token) as api:
            for a in with_task:
                st = await asana_ops.task_state(api, a.asana_task_gid, today)
                out[a.id] = st
                svc.db.update_agreement(a.id, asana_status_cache=st.status)
    return out


async def open_check(message: Message, svc: Services, mgr: Manager) -> None:
    text, markup = meeting_picker(svc, mgr, "c:m")
    await message.answer("✅ Проверить договорённости.\n" + text, reply_markup=markup)


async def report(message: Message, svc: Services, mgr: Manager, mid: str) -> None:
    m = get_meeting(svc, mgr, mid)
    if m is None:
        await message.answer("Встреча не найдена.")
        return
    if not m.agreements_done:
        await message.answer("Договорённости по этой встрече ещё выделяются. Попробуйте через пару минут.")
        return
    agrs = svc.db.agreements(mid)
    head = f"✅ <b>{html.escape(m.title)}</b>, {fmt_dt(m.start, mgr.extra_tz)}"
    if not agrs:
        await message.answer(head + "\n\nДоговорённостей на встрече не было.")
        return
    try:
        st = await statuses(svc, agrs)
        if svc.health:
            await svc.health.ok("Asana")
    except ApiError as err:
        if svc.health:
            await svc.health.fail("Asana", err)
        await message.answer("Asana сейчас не отвечает — статусы не получить. Попробуйте позже.")
        return
    lines = [head, ""]
    for a in agrs:
        s = st[a.id]
        due = s.due or a.due_date
        url = f" — {asana_ops.task_url(a.asana_task_gid)}" if a.asana_task_gid else ""
        lines.append(f"{asana_ops.STATUS_ICON[s.status]}: {html.escape(a.text)}\n"
                     f"     👤 {html.escape(_who(a))} · 📅 {_due(due) if due else 'срок не назначен'}{url}")
    rows = []
    if any(st[a.id].status == asana_ops.STATUS_NONE for a in agrs):
        rows.append([btn("📝 Поставить задачи по договорённостям без задачи", f"c:t:{mid}")])
    if any(st[a.id].status == asana_ops.STATUS_LATE for a in agrs):
        rows.append([btn("⏰ Напомнить исполнителям", f"c:r:{mid}")])
    await send_long(message, "\n".join(lines), disable_web_page_preview=True)
    if rows:
        await message.answer("Что сделать?", reply_markup=kb(rows))


async def cb_meeting(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    await cb.answer()
    svc.reset_user(manager.tg_id)
    await report(cb.message, svc, manager, cb.data.split(":", 2)[2])


async def cb_tasks(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    from meetbot.handlers.tasks import show_proposals

    await cb.answer()
    await show_proposals(cb.message, svc, manager, cb.data.split(":", 2)[2])


# --- напоминания ---------------------------------------------------------------------------------

def reminder_text(mgr: Manager, title: str, date: str, a: Agreement, due: str) -> str:
    url = asana_ops.task_url(a.asana_task_gid)
    return (f"⏰ Напоминание от {mgr.name}\n"
            f"По встрече «{title}» от {date} за вами задача, срок прошёл ({_due(due)}):\n"
            f"• {a.text}\n{url}\n\n"
            f"⏰ Reminder from {'Ivan' if mgr.key == 'ivan' else 'Aleksandr'}: a task from the meeting "
            f"«{title}» ({date}) is overdue ({_due(due)}):\n• {a.text}\n{url}")


async def _overdue(svc: Services, mgr: Manager, mid: str):
    m = get_meeting(svc, mgr, mid)
    if m is None:
        return None, []
    agrs = [a for a in svc.db.agreements(mid) if a.asana_task_gid]
    st = await statuses(svc, agrs)
    return m, [(a, st[a.id]) for a in agrs if st[a.id].status == asana_ops.STATUS_LATE]


async def cb_remind_preview(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    mid = cb.data.split(":", 2)[2]
    await cb.answer()
    try:
        m, late = await _overdue(svc, manager, mid)
    except ApiError:
        await cb.message.answer("Asana сейчас не отвечает. Попробуйте позже.")
        return
    if m is None or not late:
        await cb.message.answer("Просроченных задач нет.")
        return
    lines = ["Отправлю через корпоративного бота @IODesignbot:", ""]
    for a, s in late:
        p = ALL_BY_KEY.get(a.assignee_key)
        who = p.name if p else _who(a)
        tg = "" if (p and p.tg_id) else " — ⚠️ нет Telegram, не отправлю"
        lines.append(f"• {html.escape(who)}: {html.escape(a.text)} (срок {_due(s.due or a.due_date)}){tg}")
    a0, s0 = late[0]
    lines += ["", "Текст напоминания (пример):", html.escape(reminder_text(manager, m.title, short_date(m.start), a0,
                                                                          s0.due or a0.due_date))]
    await send_long(cb.message, "\n".join(lines), disable_web_page_preview=True)
    await cb.message.answer("Отправить?", reply_markup=kb([[btn("✅ Подтвердить", f"c:rc:{mid}"),
                                                            btn("✖️ Отмена", "c:rx")]]))


async def cb_remind_confirm(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    mid = cb.data.split(":", 2)[2]
    await cb.answer("Отправляю…")
    await cb.message.edit_reply_markup(reply_markup=None)
    if manager.test:
        log.info("Тест (%s): напоминания по встрече %s не отправлялись", manager.name, mid)
        await cb.message.answer("🧪 Тестовый режим: сотрудникам НЕ отправлено. У Ивана или Александра по этой "
                                "кнопке ушли бы напоминания из предпросмотра выше.")
        return
    if svc.corporate_bot is None:
        await cb.message.answer("Не задан токен корпоративного бота — напоминания не отправить.")
        return
    try:
        m, late = await _overdue(svc, manager, mid)
    except ApiError:
        await cb.message.answer("Asana сейчас не отвечает. Попробуйте позже.")
        return
    if m is None:
        await cb.message.answer("Встреча не найдена.")
        return
    sent, failed = [], []
    for a, s in late:
        p = ALL_BY_KEY.get(a.assignee_key)
        if not p or not p.tg_id:
            failed.append(f"{_who(a)} — нет Telegram ID в справочнике")
            continue
        try:
            await svc.corporate_bot.send_message(p.tg_id, reminder_text(manager, m.title, short_date(m.start), a,
                                                                        s.due or a.due_date),
                                                 parse_mode=None, disable_web_page_preview=True)
            sent.append(p.name)
        except TelegramForbiddenError:
            failed.append(f"{p.name} — не нажимал(а) /start в корпоративном боте @IODesignbot")
        except TelegramBadRequest as err:
            failed.append(f"{p.name} — Telegram: {err}")
    log.info("Напоминания по встрече %s от %s: отправлено %d, не отправлено %d", mid, manager.name, len(sent), len(failed))
    lines = [f"Напоминаний отправлено: {len(sent)}" + (f" ({', '.join(sent)})" if sent else "")]
    if failed:
        lines += ["Не отправлено:"] + [f"• {html.escape(f)}" for f in failed]
    await cb.message.answer("\n".join(lines))


async def cb_remind_cancel(cb: CallbackQuery) -> None:
    await cb.answer("Отменено")
    await cb.message.edit_reply_markup(reply_markup=None)


# --- последние встречи ---------------------------------------------------------------------------

async def recent(message: Message, svc: Services, mgr: Manager) -> None:
    ms = svc.db.meetings_for(mgr.access_emails, since=utcnow() - dt.timedelta(days=7))
    if not ms:
        await message.answer("За последнюю неделю встреч нет.")
        return
    lines = ["🗓 <b>Встречи за неделю</b>", ""]
    for m in ms:
        lines.append(f"• {fmt_dt(m.start, mgr.extra_tz).split(' (')[0]} — {html.escape(m.title)}\n  {m.link}")
    await send_long(message, "\n".join(lines), disable_web_page_preview=True)


def build_router() -> Router:
    r = Router()
    r.callback_query.filter(IsManager())
    r.callback_query.register(cb_meeting, F.data.startswith("c:m:"))
    r.callback_query.register(cb_tasks, F.data.startswith("c:t:"))
    r.callback_query.register(cb_remind_preview, F.data.startswith("c:r:"))
    r.callback_query.register(cb_remind_confirm, F.data.startswith("c:rc:"))
    r.callback_query.register(cb_remind_cancel, F.data == "c:rx")
    return r
