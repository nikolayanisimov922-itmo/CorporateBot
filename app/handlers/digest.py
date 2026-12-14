"""Утренний дайджест руководителей: расписание, отчёт по кнопке, вопросы к Claude.

Кнопка меню «☀️ Отчёт по проектам» — тот же дайджест в любой момент (снимок и
«прошлый дайджест» при этом НЕ сдвигаются — утром придут все изменения).
Под каждым дайджестом — «💬 Задать вопрос по дайджесту»: бот переходит в чат с
Claude, который отвечает строго по данным этого дайджеста (WhatsApp, Asana,
мастер-таблицы). Выход — кнопка «⬅️ Закончить вопросы» или любая кнопка меню.

/digest_test [alexander|nikolay|ivan] — собрать дайджест (по умолчанию всех троих)
и прислать ТОЛЬКО админу. Если у получателя ещё нет «снимка», тест его сохраняет —
со следующего настоящего дайджеста будут видны изменения.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import keyboards as kb
from app.claude_answer import describe_error, render_markdown
from app.transcribe import voice_to_text

from app.digest import (
    BUILD_BEFORE,
    BY_ID,
    BY_KEY,
    LATE_LIMIT,
    NAMES_DAT,
    RECIPIENTS,
    UTC,
    DigestStore,
    build,
    commit,
    archive,
    load_context,
    save_context,
    send_time,
    slots,
)
import html

from app.notify import alert_admin
from app.wa_monitor import split_lines, strip_html

router = Router()
_store: DigestStore | None = None
_test_running = False


def store() -> DigestStore:
    global _store
    if _store is None:
        _store = DigestStore()
    return _store


CB_ASK = "dg:ask"
_building: set[int] = set()  # кто сейчас ждёт отчёт по кнопке


class DigestChat(StatesGroup):
    chat = State()


def allowed(config, user_id: int) -> bool:
    """Отчёт и вопросы — получателям дайджеста и админу."""
    return user_id in BY_ID or config.is_admin(user_id)


def profile(user_id: int):
    """Чей дайджест собирать: свой; админу (не из списка) — как Николаю."""
    return BY_ID.get(user_id) or BY_KEY["nikolay"]


def _ask_kb(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💬 Задать вопрос по дайджесту", callback_data=f"{CB_ASK}:{key}")
    ]])


async def _send(bot, chat_id: int, messages: list[str], ask_key: str | None = None) -> None:
    """Дайджест частями; под последней частью — кнопка вопросов."""
    for i, m in enumerate(messages):
        markup = _ask_kb(ask_key) if ask_key and i == len(messages) - 1 else None
        try:
            await bot.send_message(chat_id, m, disable_web_page_preview=True, reply_markup=markup)
        except TelegramBadRequest as err:
            if "parse" not in str(err).lower() and "entit" not in str(err).lower():
                raise
            logging.warning("Дайджест: Telegram не принял разметку — отправляю без неё")
            await bot.send_message(chat_id, strip_html(m), parse_mode=None,
                                   disable_web_page_preview=True, reply_markup=markup)


async def _deliver(bot, chat_id: int, b, kind: str = "scheduled") -> None:
    save_context(chat_id, b.recipient.key, b.context)
    await _send(bot, chat_id, b.messages, ask_key=b.recipient.key)
    archive(b, chat_id, kind)


# --- ☀️ Отчёт по проектам (по кнопке) -------------------------------------------------------

@router.message(F.text == kb.BTN_DIGEST)
async def on_demand(message: Message, state: FSMContext, config, sheets, knowledge) -> None:
    uid = message.from_user.id
    if not allowed(config, uid):
        await message.answer("⛔ У вас нет доступа к отчёту по проектам.")
        return
    if uid in _building:
        await message.answer("⏳ Ваш отчёт уже собирается — дождитесь его, пожалуйста.")
        return
    await state.clear()
    _building.add(uid)
    r = profile(uid)
    await message.answer("⏳ Собираю отчёт по проектам: WhatsApp, Asana, мастер-таблицы. "
                         "Это займёт 3–5 минут.")

    async def run() -> None:
        try:
            built = await build([r], config, sheets, knowledge.answerer, store())
            await _deliver(message.bot, message.chat.id, built[0], "on_demand")
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: отчёт по кнопке не собрался")
            await message.answer("😕 Не получилось собрать отчёт. Попробуйте позже — админ уже знает.")
            await alert_admin(message.bot, config, f"⚠️ Отчёт по проектам по кнопке не собрался ({r.name}).")
        finally:
            _building.discard(uid)

    asyncio.create_task(run())


# --- 💬 Вопросы по дайджесту ------------------------------------------------------------------

@router.callback_query(F.data.startswith(f"{CB_ASK}:"))
async def ask_start(callback: CallbackQuery, state: FSMContext, config) -> None:
    uid = callback.from_user.id
    if not allowed(config, uid):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return
    key = callback.data.split(":")[-1]
    if key not in BY_KEY or not load_context(callback.message.chat.id, key):
        await callback.answer("Данных этого дайджеста уже нет — запросите «☀️ Отчёт по проектам».", show_alert=True)
        return
    await callback.answer()
    await state.set_state(DigestChat.chat)
    await state.update_data(digest_key=key, history=[])
    await callback.message.answer(
        "💬 <b>Вопросы по дайджесту</b>\n\n"
        "Спросите текстом или голосом — по чатам WhatsApp, проектам в Asana или мастер-таблицам. "
        "Например: «что с 326-02?», «какие проекты у Полины без движения?», «сколько осталось получить по США?»\n\n"
        "Отвечаю только по данным этого дайджеста. Закончить — кнопка внизу.",
        reply_markup=kb.digest_chat_menu(),
    )


@router.message(DigestChat.chat, F.text == kb.BTN_DIGEST_EXIT)
async def ask_exit(message: Message, state: FSMContext, config) -> None:
    await state.clear()
    await message.answer("Готово. Возвращаю главное меню.", reply_markup=kb.main_menu(config.is_admin(message.from_user.id)))


@router.message(DigestChat.chat, F.text | F.voice)
async def ask_question(message: Message, state: FSMContext, config, knowledge, transcriber) -> None:
    if not allowed(config, message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    key = data.get("digest_key", "nikolay")
    context = load_context(message.chat.id, key)
    if not context or knowledge.answerer is None:
        await state.clear()
        await message.answer("Данных дайджеста нет — запросите «☀️ Отчёт по проектам».",
                             reply_markup=kb.main_menu(config.is_admin(message.from_user.id)))
        return
    question = message.text or ""
    if message.voice:
        try:
            question, _ = await voice_to_text(message.bot, message.voice, transcriber)
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: не удалось распознать голосовой вопрос")
            question = ""
        if not question:
            await message.answer("Не расслышал вопрос — попробуйте ещё раз или напишите текстом.")
            return
    await message.bot.send_chat_action(message.chat.id, "typing")
    history = list(data.get("history", []))
    try:
        answer = await knowledge.answerer.answer_digest_question(
            context, history, question, model=config.digest_model
        )
    except Exception as err:  # noqa: BLE001
        logging.exception("Дайджест: Claude не ответил на вопрос")
        await message.answer("😕 Не получилось ответить. Попробуйте ещё раз чуть позже.")
        await alert_admin(message.bot, config, "⚠️ Вопрос по дайджесту: Claude не ответил. "
                                               + html.escape(describe_error(err)))
        return
    history += [{"role": "user", "content": question}, {"role": "assistant", "content": answer or "—"}]
    await state.update_data(history=history[-12:])
    prefix = f"🎙 <i>{html.escape(question)}</i>\n\n" if message.voice else ""
    for part in split_lines(prefix + render_markdown(answer or "Не нашёл ответа в данных дайджеста.")):
        try:
            await message.answer(part, disable_web_page_preview=True)
        except TelegramBadRequest:
            await message.answer(strip_html(part), parse_mode=None)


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
                await _deliver(message.bot, message.chat.id, b, "test")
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
                await _deliver(bot, b.recipient.user_id, b)
                commit(st, b, dt.datetime.now(UTC), sent=True)
                logging.info("Дайджест отправлен: %s (%d сообщ.)", b.recipient.key, len(b.messages))
            except Exception as err:  # noqa: BLE001
                logging.exception("Дайджест: не доставлен %s", b.recipient.key)
                await alert_admin(bot, config, f"⚠️ Дайджест для {NAMES_DAT[b.recipient.key]} не доставлен: "
                                               f"{type(err).__name__}")
    except Exception as err:  # noqa: BLE001
        logging.exception("Дайджест: сборка упала")
        await alert_admin(bot, config, html.escape(f"⚠️ Утренний дайджест не собрался: {type(err).__name__}: {err}"[:500]))
