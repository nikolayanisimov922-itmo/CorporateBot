"""📝 Поставить задачи (ТЗ, раздел 8).

Каждая договорённость без задачи — отдельный блок с кнопками «Поставить · Изменить ·
Пропустить», внизу «Поставить все» и «Отмена». Ни одна задача не создаётся без нажатия
кнопки; повторное нажатие не создаёт дубль (asana_task_gid в базе).
Доступ к договорённости проверяется в базе по почте руководителя на каждом нажатии.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from app.asana_client import AsanaClient
from app.people import ALL_BY_KEY, ALL_PEOPLE, match_people
from meetbot import asana_ops
from meetbot.access import IsManager
from meetbot.config import Manager
from meetbot.db import Agreement, MeetingRow
from meetbot.handlers.common import btn, get_meeting, kb, meeting_picker
from meetbot.retry import ApiError
from meetbot.services import Draft, Services
from meetbot.textutil import add_workdays, fmt_dt, norm_number, parse_date
from meetbot.timeutil import now_dubai

log = logging.getLogger(__name__)
NO_PROJECT = "-"


def _today() -> dt.date:
    return now_dubai().date()


def make_draft(a: Agreement) -> Draft:
    due = a.due_date
    default = not due
    if default:
        due = add_workdays(_today(), 3).isoformat()
    return Draft(aid=a.id, meeting_id=a.meeting_id, text=a.text, assignee_key=a.assignee_key,
                 assignee_raw=a.assignee_raw, due=due, due_default=default, project_number=a.project_number)


async def resolve_places(svc: Services, d: Draft) -> None:
    """Куда ставить: проект объекта по номеру + личный проект исполнителя (раздел 8)."""
    d.projects, d.options, d.note, d.need_place = [], [], "", False
    found: list[dict] = []
    asana_down = False
    if d.project_number and svc.config.asana_token:
        try:
            async with AsanaClient(svc.config.asana_token) as api:
                found = await asana_ops.projects_by_number(api, svc.config.asana_workspace, d.project_number)
        except ApiError as err:
            log.warning("Asana: проекты по номеру %s: %s", d.project_number, err)
            asana_down = True
            d.note = f"Asana не ответила — проект {d.project_number} не подобран"
        if asana_down:
            pass
        elif len(found) == 1:
            d.projects.append((found[0]["gid"], found[0]["name"]))
        elif len(found) > 1:
            d.options = [(p["gid"], p["name"]) for p in found[:8]]
            d.need_place = True
        else:
            d.note = f"проект {d.project_number} в Asana не найден"
    personal = asana_ops.personal_project(d.assignee_key)
    if personal:
        p = ALL_BY_KEY[d.assignee_key]
        d.projects.append((personal, f"личный проект {p.gen}"))
    if not d.projects and not d.options:
        d.options = [(gid, f"личный проект {ALL_BY_KEY[key].gen}") for key, gid in asana_ops.personal_projects()]
        d.options.append((NO_PROJECT, "без проекта (только исполнитель)"))
        d.need_place = True
    d.resolved = not asana_down


def draft_text(d: Draft) -> str:
    p = ALL_BY_KEY.get(d.assignee_key)
    who = p.name if p else (f"не определён («{html.escape(d.assignee_raw)}»)" if d.assignee_raw else "не определён")
    due = dt.date.fromisoformat(d.due).strftime("%d.%m.%Y") + (" (срок не прозвучал: +3 рабочих дня)" if d.due_default else "")
    where = ", ".join(f"«{html.escape(n)}»" for _, n in d.projects) or ("нужно выбрать" if d.need_place else "—")
    if d.need_place and d.projects:
        where += " + проект объекта — нужно выбрать"
    lines = [f"📝 <b>{html.escape(d.text)}</b>", f"👤 {who}", f"📅 {due}", f"📁 {where}"]
    if d.note:
        lines.append(f"ℹ️ {html.escape(d.note)}")
    return "\n".join(lines)


def draft_kb(d: Draft):
    return kb([[btn("✅ Поставить", f"t:ok:{d.aid}"), btn("✏️ Изменить", f"t:ed:{d.aid}"),
                btn("⏭ Пропустить", f"t:sk:{d.aid}")]])


def footer_kb(mid: str):
    return kb([[btn("✅ Поставить все", f"t:all:{mid}"), btn("✖️ Отмена", "t:x")]])


async def _draft(svc: Services, uid: int, aid: int, mgr: Manager) -> tuple[Draft | None, Agreement | None]:
    a = svc.db.agreement_for(aid, mgr.access_emails)
    if a is None:
        return None, None
    d = svc.drafts.setdefault(uid, {}).get(aid)
    if d is None:
        d = make_draft(a)
        svc.drafts[uid][aid] = d
    if not d.resolved:
        await resolve_places(svc, d)
    return d, a


# --- вход: выбор встречи и показ предложений -------------------------------------------------

async def open_tasks(message: Message, svc: Services, mgr: Manager) -> None:
    text, markup = meeting_picker(svc, mgr, "t:m")
    await message.answer("📝 Поставить задачи.\n" + text, reply_markup=markup)


async def show_proposals(message: Message, svc: Services, mgr: Manager, mid: str, person: str = "") -> None:
    uid = mgr.tg_id
    m = get_meeting(svc, mgr, mid)
    if m is None:
        await message.answer("Встреча не найдена.")
        return
    if not m.agreements_done:
        await message.answer("Договорённости по этой встрече ещё выделяются. Попробуйте через пару минут.")
        return
    agrs = svc.db.agreements(mid)
    pending = [a for a in agrs if not a.asana_task_gid]
    done = [a for a in agrs if a.asana_task_gid]
    note = ""
    if person:
        keys = {p.key for p in match_people(person)}
        chosen = [a for a in pending if a.assignee_key in keys]
        if chosen:
            pending = chosen
        else:
            note = f"\nДоговорённостей с «{html.escape(person)}» не нашёл — показываю все."
    head = f"📝 <b>{html.escape(m.title)}</b>, {fmt_dt(m.start, mgr.extra_tz)}{note}"
    if done:
        head += "\n\nУже в Asana:\n" + "\n".join(f"• {html.escape(a.text)}" for a in done)
    if not pending:
        await message.answer(head + "\n\nДоговорённостей без задачи нет.")
        return
    await message.answer(head + f"\n\nПредлагаю задач: {len(pending)}. Ничего не ставлю без вашей кнопки.")
    svc.drafts[uid] = {}
    try:
        for a in pending:
            d = make_draft(a)
            svc.drafts[uid][a.id] = d
            await resolve_places(svc, d)
            await message.answer(draft_text(d), reply_markup=draft_kb(d))
    except ApiError as err:
        await svc.health.fail("Asana", err) if svc.health else None
        await message.answer("Asana сейчас не отвечает — не смог подобрать проекты. Попробуйте позже.")
        return
    await message.answer("Все задачи сразу:", reply_markup=footer_kb(mid))


async def cb_meeting(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    await cb.answer()
    svc.reset_user(manager.tg_id)
    await show_proposals(cb.message, svc, manager, cb.data.split(":", 2)[2])


async def from_text(message: Message, svc: Services, mgr: Manager, text: str) -> None:
    """«Поставь задачи по последней встрече», «Поставь Аяне то, что обсуждали»."""
    from meetbot.handlers.qa import candidates

    cands = candidates(svc, mgr)
    if not cands:
        await message.answer("За последние 3 недели встреч нет.")
        return
    pick = await svc.ai.pick_meetings(text, cands, 1)
    if len(pick["ids"]) == 1 and not pick["unclear"]:
        await show_proposals(message, svc, mgr, pick["ids"][0], pick["person"])
        return
    ids = pick["ids"] or [c["id"] for c in cands[:5]]
    rows = []
    for mid in ids[:5]:
        m = get_meeting(svc, mgr, mid)
        if m:
            rows.append([btn(f"{m.title[:40]} {fmt_dt(m.start).split(',')[0][:5]}", f"t:m:{mid}")])
    await message.answer("Уточните, по какой встрече ставить задачи:", reply_markup=kb(rows))


# --- кнопки под задачей -------------------------------------------------------------------------

async def cb_ok(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    aid = int(cb.data.split(":")[2])
    d, a = await _draft(svc, manager.tg_id, aid, manager)
    if d is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    if a.asana_task_gid or d.done_gid:
        await cb.answer("Уже в Asana")
        return
    if not d.assignee_key or not ALL_BY_KEY.get(d.assignee_key):
        await cb.answer()
        await cb.message.answer(f"Кому поставить «{html.escape(d.text)}»?", reply_markup=people_kb(aid))
        return
    if d.need_place:
        await cb.answer()
        rows = [[btn(n, f"t:pp:{aid}:{i}")] for i, (_, n) in enumerate(d.options)]
        await cb.message.answer(f"Куда поставить «{html.escape(d.text)}»?", reply_markup=kb(rows))
        return
    await cb.answer("Ставлю…")
    result = await create(svc, manager, d)
    await _show_result(cb, d, result)


def people_kb(aid: int):
    rows, row = [], []
    for p in ALL_PEOPLE:
        if p.key == "ivan":
            continue
        row.append(btn(p.name, f"t:pa:{aid}:{p.key}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return kb(rows)


async def cb_pick_person(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    _, _, aid, key = cb.data.split(":", 3)
    d, _ = await _draft(svc, manager.tg_id, int(aid), manager)
    if d is None or key not in ALL_BY_KEY:
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    d.assignee_key = key
    await resolve_places(svc, d)
    await cb.message.edit_text(draft_text(d), reply_markup=draft_kb(d))


async def cb_pick_place(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    _, _, aid, idx = cb.data.split(":", 3)
    d, _ = await _draft(svc, manager.tg_id, int(aid), manager)
    if d is None or not idx.isdigit() or int(idx) >= len(d.options):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    gid, name = d.options[int(idx)]
    if gid != NO_PROJECT:
        d.projects.insert(0, (gid, name))
    d.options, d.need_place = [], False
    await cb.message.edit_text(draft_text(d), reply_markup=draft_kb(d))


async def cb_skip(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    aid = int(cb.data.split(":")[2])
    d, _ = await _draft(svc, manager.tg_id, aid, manager)
    if d is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    d.skipped = True
    await cb.answer("Пропущено")
    await cb.message.edit_text(draft_text(d) + "\n\n⏭ Пропущено", reply_markup=None)


async def cb_edit(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    aid = int(cb.data.split(":")[2])
    d, _ = await _draft(svc, manager.tg_id, aid, manager)
    if d is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    svc.qa_mode.pop(manager.tg_id, None)
    svc.editing[manager.tg_id] = aid
    await cb.message.answer(f"Что поменять в задаче «{html.escape(d.text)}»? Напишите обычным сообщением: "
                            "текст, исполнителя, срок или номер проекта.")


async def apply_edit(message: Message, svc: Services, mgr: Manager, text: str) -> None:
    aid = svc.editing.pop(mgr.tg_id)
    d, _ = await _draft(svc, mgr.tg_id, aid, mgr)
    if d is None:
        return
    current = {"text": d.text, "assignee": ALL_BY_KEY[d.assignee_key].name if d.assignee_key in ALL_BY_KEY else "",
               "due": d.due, "project_number": d.project_number}
    changes = await svc.ai.parse_edit(text, current, _today())
    notes = []
    if changes.get("text"):
        d.text = str(changes["text"]).strip()[:500]
    if changes.get("assignee"):
        hits = match_people(str(changes["assignee"]))
        if len(hits) == 1:
            d.assignee_key, d.assignee_raw = hits[0].key, str(changes["assignee"])
        else:
            notes.append(f"исполнителя «{changes['assignee']}» не узнал — выберите кнопкой при постановке")
            d.assignee_key, d.assignee_raw = "", str(changes["assignee"])
    if changes.get("due"):
        due = parse_date(str(changes["due"]))
        if due:
            d.due, d.due_default = due.isoformat(), False
    if "project_number" in changes:
        d.project_number = norm_number(str(changes.get("project_number") or ""))
    if not changes:
        notes.append("не понял правку — задача без изменений")
    try:
        await resolve_places(svc, d)
    except ApiError:
        notes.append("Asana не ответила — проекты подберу при постановке")
        d.resolved = False
    svc.db.update_agreement(aid, text=d.text, assignee_key=d.assignee_key, due_date=d.due if not d.due_default else "",
                            project_number=d.project_number)
    extra = ("\nℹ️ " + "; ".join(notes)) if notes else ""
    await message.answer(draft_text(d) + extra, reply_markup=draft_kb(d))


async def cb_all(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    mid = cb.data.split(":", 2)[2]
    if get_meeting(svc, manager, mid) is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer("Ставлю…")
    drafts = [d for d in svc.drafts.get(manager.tg_id, {}).values() if d.meeting_id == mid]
    if not drafts:  # после перезапуска бота — заново из базы
        for a in svc.db.agreements(mid):
            if not a.asana_task_gid:
                d, _ = await _draft(svc, manager.tg_id, a.id, manager)
                drafts.append(d)
    ok, wait = [], []
    for d in drafts:
        if d.skipped or d.done_gid:
            continue
        if not d.resolved:
            await resolve_places(svc, d)
        if not d.assignee_key or d.need_place:
            wait.append(d.text)
            continue
        res = await create(svc, manager, d)
        good = res.startswith("✅") or res == TEST_RESULT
        (ok if good else wait).append(d.text if good else f"{d.text} — {res}")
    if manager.test:
        lines = [f"🧪 Тестовый режим: в Asana НЕ поставлено. У руководителя было бы поставлено задач: {len(ok)}."]
        lines += [f"• {html.escape(t)}" for t in ok]
    else:
        lines = [f"Поставлено задач: {len(ok)}."]
    if wait:
        lines.append("Не поставлены (нужно выбрать исполнителя или проект кнопкой «Поставить» под задачей):")
        lines += [f"• {html.escape(t)}" for t in wait]
    await cb.message.answer("\n".join(lines))


async def cb_cancel(cb: CallbackQuery, svc: Services, manager: Manager) -> None:
    svc.drafts.pop(manager.tg_id, None)
    svc.editing.pop(manager.tg_id, None)
    await cb.answer("Отменено")
    await cb.message.answer("Отменено. Задачи не ставились.")


# --- создание задачи ----------------------------------------------------------------------------

async def create(svc: Services, mgr: Manager, d: Draft) -> str:
    a = svc.db.agreement_for(d.aid, mgr.access_emails)
    if a is None:
        return "нет доступа"
    if a.asana_task_gid:
        d.done_gid = a.asana_task_gid
        return "✅ уже в Asana"
    if d.aid in svc.creating:
        return "уже ставится"
    m: MeetingRow = get_meeting(svc, mgr, d.meeting_id)
    person = ALL_BY_KEY.get(d.assignee_key)
    if mgr.test:
        log.info("Тест (%s): задача по договорённости %s в Asana не ставилась", mgr.name, d.aid)
        return TEST_RESULT
    svc.creating.add(d.aid)
    try:
        async with AsanaClient(svc.config.asana_token) as api:
            ws = svc.config.asana_workspace
            who = await asana_ops.assignee_gid(api, ws, person) if person else None
            if person and not who:
                return f"{person.name} не найден(а) в Asana"
            notes = (f"Встреча: {m.title} от {fmt_dt(m.start).split(',')[0]}. Поручил: {mgr.name}. "
                     f"Транскрипт: {m.link}. Поставлено через бота встреч.")
            gid = await asana_ops.create_task(api, ws, name=d.text, assignee=who, due=d.due, notes=notes,
                                              projects=[g for g, _ in d.projects])
        if not svc.db.set_task_gid_if_empty(d.aid, gid):
            log.warning("Договорённость %s: gid уже был записан", d.aid)
        d.done_gid = gid
        log.info("Задача Asana %s по договорённости %s (%s)", gid, d.aid, mgr.name)
        if svc.health:
            await svc.health.ok("Asana")
        return "✅"
    except ApiError as err:
        log.warning("Asana: задача по договорённости %s: %s", d.aid, err)
        if svc.health and err.retryable:
            await svc.health.fail("Asana", err)
        return f"Asana не приняла задачу ({err.status or 'сеть'})"
    finally:
        svc.creating.discard(d.aid)


TEST_RESULT = "🧪 тест"


async def _show_result(cb: CallbackQuery, d: Draft, result: str) -> None:
    if result == TEST_RESULT:
        text = draft_text(d) + ("\n\n🧪 Тестовый режим: в Asana НЕ поставлено. "
                                "У Ивана или Александра по этой кнопке задача была бы создана именно такой.")
        await cb.message.edit_text(text, reply_markup=None, disable_web_page_preview=True)
        return
    if result.startswith("✅"):
        text = draft_text(d) + f"\n\n✅ Поставлено в Asana: {asana_ops.task_url(d.done_gid)}"
        await cb.message.edit_text(text, reply_markup=None, disable_web_page_preview=True)
    else:
        await cb.message.answer(f"«{html.escape(d.text)}»: {html.escape(result)}")


def build_router() -> Router:
    r = Router()
    r.callback_query.filter(IsManager())
    r.callback_query.register(cb_meeting, F.data.startswith("t:m:"))
    r.callback_query.register(cb_ok, F.data.startswith("t:ok:"))
    r.callback_query.register(cb_pick_person, F.data.startswith("t:pa:"))
    r.callback_query.register(cb_pick_place, F.data.startswith("t:pp:"))
    r.callback_query.register(cb_skip, F.data.startswith("t:sk:"))
    r.callback_query.register(cb_edit, F.data.startswith("t:ed:"))
    r.callback_query.register(cb_all, F.data.startswith("t:all:"))
    r.callback_query.register(cb_cancel, F.data == "t:x")
    return r
