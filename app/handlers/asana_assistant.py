"""«✅ Asana: задачи» — чат сотрудника с Claude по его проектам в Asana.

Кнопка в меню → выбор себя (сотрудник видит только свою кнопку, руководители и
админ — всех) → чат: текст или голос. Изменения — только после «✅ Подтвердить».
Выход — «⬅️ Выйти из Asana» или любая кнопка главного меню.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import keyboards as kb
from app.asana_assistant import (
    detect_lang, BY_KEY, BY_TG, MANAGERS, PEOPLE, TOOLS, Person, Session, all_projects, drop_cache, project_members,
    resolve_person, users,
)
from app.asana_client import AsanaClient
from app.claude_answer import describe_error, render_markdown
from app.expenses import now_dubai
from app.notify import alert_admin
from app.transcribe import voice_to_text
from app.wa_monitor import split_lines, strip_html

router = Router()
CB = "as"

_sessions: dict[int, Session] = {}  # Telegram ID → сессия (выбранный сотрудник, неподтверждённые действия)
_busy: set[int] = set()


class AsanaChat(StatesGroup):
    chat = State()


def _alternate(msgs: list[dict]) -> list[dict]:
    """Склеиваем подряд идущие реплики одной роли (служебные записи о подтверждении)."""
    out: list[dict] = []
    for m in msgs:
        if out and out[-1]["role"] == m["role"]:
            out[-1] = {"role": m["role"], "content": out[-1]["content"] + "\n\n" + m["content"]}
        else:
            out.append(dict(m))
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def is_manager(config, uid: int) -> bool:
    return uid in MANAGERS or config.is_admin(uid)


def can_act_as(config, uid: int, p: Person) -> bool:
    return is_manager(config, uid) or p.tg_id == uid


def _people_kb(people: list[Person]) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(text=p.label, callback_data=f"{CB}:p:{p.key}") for p in people]
    return InlineKeyboardMarkup(inline_keyboard=[btns[i:i + 3] for i in range(0, len(btns), 3)])


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить / Confirm", callback_data=f"{CB}:ok"),
        InlineKeyboardButton(text="✖️ Отмена / Cancel", callback_data=f"{CB}:no"),
    ]])


async def _reply(message: Message, text: str, markup=None) -> None:
    parts = split_lines(text) or ["—"]
    for i, part in enumerate(parts):
        mk = markup if i == len(parts) - 1 else None
        try:
            await message.answer(part, reply_markup=mk, disable_web_page_preview=True)
        except TelegramBadRequest:
            await message.answer(strip_html(part), reply_markup=mk, parse_mode=None)


@router.message(F.text.in_({kb.BTN_ASANA, kb.BTN_ASANA_OLD}))
async def open_asana(message: Message, state: FSMContext, config) -> None:
    uid = message.from_user.id
    if not config.asana_token:
        await message.answer("⚙️ Asana пока не подключена к боту. Сообщите Николаю @Nikolay_ioio.\n⚙️ Asana is not connected yet. Please contact Nikolay @Nikolay_ioio.")
        return
    if is_manager(config, uid):
        await message.answer("✅ <b>Asana: задачи / tasks</b>\n\nЗа кого работаем? Выберите сотрудника:\nWho are we working for? Choose an employee:",
                             reply_markup=_people_kb(PEOPLE))
        return
    p = BY_TG.get(uid)
    if p is None:
        await message.answer("⛔ У вас нет доступа к Asana через бота. Обратитесь к Николаю @Nikolay_ioio.\n⛔ You don't have access to Asana via the bot. Please contact Nikolay @Nikolay_ioio.")
        return
    await message.answer("✅ <b>Asana: задачи / tasks</b>\n\nНажмите своё имя / Tap your name:", reply_markup=_people_kb([p]))


@router.callback_query(F.data.startswith(f"{CB}:p:"))
async def choose_person(callback: CallbackQuery, state: FSMContext, config) -> None:
    uid = callback.from_user.id
    p = BY_KEY.get(callback.data.split(":")[-1])
    if p is None or not can_act_as(config, uid, p):
        await callback.answer("⛔ Можно выбрать только себя / You can only choose yourself", show_alert=True)
        return
    await callback.answer()
    try:
        async with AsanaClient(config.asana_token) as api:
            user = await resolve_person(api, config.asana_workspace, p)
            s = Session(p, user or {}, config.asana_workspace, config.asana_token, now_dubai().date())
            n = len(await s.scope(api)) if user else 0
    except Exception as err:  # noqa: BLE001
        logging.exception("Asana-помощник: не удалось подключиться")
        await callback.message.answer("😕 Asana сейчас не отвечает. Попробуйте позже.\n😕 Asana is not responding. Please try later.")
        await alert_admin(callback.bot, config, "⚠️ Asana-помощник: " + html.escape(f"{type(err).__name__}: {err}"[:300]))
        return
    if not user:
        await callback.message.answer(
            f"😕 Не нашёл пользователя Asana для «{p.name}». Сообщите Николаю @Nikolay_ioio — он поправит настройку.")
        await alert_admin(callback.bot, config, f"⚠️ Asana-помощник: не найден пользователь Asana для {p.name} "
                                                f"(ищу «{html.escape(p.asana_name)}»).")
        return
    _sessions[uid] = s
    await state.set_state(AsanaChat.chat)
    await state.update_data(asana_person=p.key, history=[])
    await callback.message.answer(
        f"✅ Работаем с проектами <b>{p.gen}</b> в Asana — их {n} (где {p.name} в участниках проекта).\n"
        "Пишите текстом или голосом: «сводка по моим проектам», «где давно не отмечались задачи?», "
        "«какие задачи остались по 385?», «отметь в 385 задачу по визуализациям», "
        "«поставь Омару задачу в 392 „Замер“ на пятницу», «сделай отчёт по 385».\n"
        "Изменения в Asana — только после кнопки «✅ Подтвердить».\n\n"
        f"🇬🇧 Working with <b>{p.name_en}</b>'s projects in Asana — {n} (where {p.name_en} is a project member).\n"
        "Write or send a voice message: “summary of my projects”, “where haven't tasks been checked off for a while?”, "
        "“what tasks are left in 385?”, “mark the visualization task in 385 as done”, "
        "“create a task for Omar in 392 ‘Measurements’ due Friday”, “write a status update for 385”.\n"
        "Changes in Asana happen only after you tap “✅ Confirm”.",
        reply_markup=kb.asana_chat_menu(),
    )


@router.message(AsanaChat.chat, F.text.in_({kb.BTN_ASANA_EXIT, "⬅️ Выйти из Asana"}))
async def exit_asana(message: Message, state: FSMContext, config) -> None:
    _sessions.pop(message.from_user.id, None)
    await state.clear()
    await message.answer("Готово, вышли из Asana. / Done, you left Asana.", reply_markup=kb.main_menu(config.is_admin(message.from_user.id)))


@router.message(AsanaChat.chat, F.text | F.voice)
async def ask(message: Message, state: FSMContext, config, knowledge, transcriber) -> None:
    uid = message.from_user.id
    data = await state.get_data()
    s = _sessions.get(uid)
    if s is None or s.person.key != data.get("asana_person") or knowledge.answerer is None:
        await state.clear()
        await message.answer("Сессия Asana закончилась — нажмите «✅ Asana: задачи / tasks» ещё раз.\nThe Asana session has ended — tap «✅ Asana: задачи / tasks» again.",
                             reply_markup=kb.main_menu(config.is_admin(uid)))
        return
    if uid in _busy:
        await message.answer("⏳ Ещё обрабатываю прошлый запрос… / Still working on your previous request…")
        return
    question = message.text or ""
    if message.voice:
        try:
            question, _ = await voice_to_text(message.bot, message.voice, transcriber)
        except Exception:  # noqa: BLE001
            logging.exception("Asana-помощник: не распознал голос")
            question = ""
        if not question:
            await message.answer("Не расслышал — повторите или напишите текстом. / Couldn't hear you — please repeat or type it.")
            return
    dropped = bool(s.pending)
    s.pending.clear()  # новое сообщение отменяет неподтверждённые действия
    s.today = now_dubai().date()
    s.lang = detect_lang(question)
    _busy.add(uid)
    await message.bot.send_chat_action(message.chat.id, "typing")
    try:
        history = list(data.get("history", []))
        answer = await knowledge.answerer.run_tools(
            s.system_prompt(), _alternate(history + [{"role": "user", "content": question}]), TOOLS, s.run,
            model=config.digest_model,
        )
    except Exception as err:  # noqa: BLE001
        logging.exception("Asana-помощник: ошибка")
        await message.answer(s.L("😕 Не получилось выполнить запрос. Попробуйте ещё раз чуть позже.", "😕 Couldn't complete the request. Please try again a bit later."))
        await alert_admin(message.bot, config, "⚠️ Asana-помощник: " + html.escape(describe_error(err)))
        return
    finally:
        _busy.discard(uid)
    history += [{"role": "user", "content": question}, {"role": "assistant", "content": answer or "—"}]
    await state.update_data(history=history[-16:])
    text = (f"🎙 <i>{html.escape(question)}</i>\n\n" if message.voice else "")
    if dropped:
        text += s.L("<i>(прошлое неподтверждённое действие отменено)</i>\n\n", "<i>(the previous unconfirmed action was cancelled)</i>\n\n")
    text += render_markdown(answer or "—")
    if s.pending:
        text += s.L("\n\n<b>Подтвердите изменения в Asana:</b>\n", "\n\n<b>Please confirm the changes in Asana:</b>\n") + "\n".join(
            f"• {html.escape(a.text)}" for a in s.pending)
        await _reply(message, text, _confirm_kb())
    else:
        await _reply(message, text)


@router.callback_query(F.data.in_({f"{CB}:ok", f"{CB}:no"}))
async def confirm(callback: CallbackQuery, state: FSMContext, config) -> None:
    uid = callback.from_user.id
    s = _sessions.get(uid)
    if s is None or not s.pending:
        await callback.answer("Нечего подтверждать / Nothing to confirm", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    data = await state.get_data()
    history = list(data.get("history", []))
    if callback.data.endswith(":no"):
        texts = [a.text.splitlines()[0] for a in s.pending]
        s.pending.clear()
        history.append({"role": "user", "content": "[Сотрудник отменил: " + "; ".join(texts) + "]"})
        await state.update_data(history=history[-16:])
        await callback.message.answer(s.L("✖️ Отменено, в Asana ничего не меняли.", "✖️ Cancelled, nothing was changed in Asana."))
        return
    try:
        results = await s.execute()
    except Exception as err:  # noqa: BLE001
        logging.exception("Asana-помощник: не удалось выполнить изменения")
        await callback.message.answer(s.L("😕 Asana не приняла изменения. Попробуйте позже.", "😕 Asana did not accept the changes. Please try later."))
        await alert_admin(callback.bot, config, "⚠️ Asana-помощник (запись): " + html.escape(f"{err}"[:300]))
        return
    history.append({"role": "user", "content": "[Выполнено в Asana после подтверждения: " + "; ".join(results) + "]"})
    await state.update_data(history=history[-16:])
    await callback.message.answer("\n".join(html.escape(r) for r in results))
    logging.info("Asana-помощник: %s (%s) — %s", s.person.key, uid, results)


@router.message(Command("asana_check"))
async def asana_check(message: Message, command: CommandObject, config) -> None:
    """Админ: /asana_check — кого бот нашёл в Asana и сколько у каждого проектов."""
    if not config.is_admin(message.from_user.id):
        return
    if not config.asana_token:
        await message.answer("Нет ASANA_TOKEN в .env.")
        return
    await message.answer("🔎 Проверяю Asana…")
    drop_cache()
    want = (command.args or "").strip().casefold()
    try:
        async with AsanaClient(config.asana_token) as api:
            us = await users(api, config.asana_workspace)
            projs = await all_projects(api, config.asana_workspace)
            with_members = sum(1 for p in projs if p.get("members"))
            lines = [f"🔎 <b>Asana</b>: пользователей {len(us)}, активных проектов {len(projs)}, "
                     f"с участниками в ответе API: {with_members}", ""]
            for p in PEOPLE:
                if want and want not in p.name.casefold() and want not in p.key:
                    continue
                u = await resolve_person(api, config.asana_workspace, p)
                if not u:
                    similar = [x.get("name") for x in us if p.asana_name.split()[0].casefold() in (x.get("name") or "").casefold()]
                    lines.append(f"❌ {p.name}: не найден (ищу «{html.escape(p.asana_name)}»"
                                 + (f", почта {html.escape(p.email)}" if p.email else "") + ")"
                                 + (f"; похожие: {html.escape(', '.join(similar[:5]))}" if similar else ""))
                    continue
                s = Session(p, u, config.asana_workspace, config.asana_token, now_dubai().date())
                mine = await s.scope(api)
                gid_note = "" if not p.asana_gid or p.asana_gid == u["gid"] else " (номер из ссылки не совпал — нашёл по имени)"
                lines.append(f"✅ {p.name} → {html.escape(u.get('name') or '')} ({html.escape(u.get('email') or 'почта скрыта')}): "
                             f"проектов {len(mine)}{gid_note}")
    except Exception as err:  # noqa: BLE001
        logging.exception("asana_check")
        await message.answer("❌ " + html.escape(f"{type(err).__name__}: {err}"[:400]))
        return
    await _reply(message, "\n".join(lines))
