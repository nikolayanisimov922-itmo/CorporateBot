"""Функция «Договорённости с клиентом».

Поток: кнопка → проект → голосовое или текст → распознавание (Whisper) →
оформление (Claude, строго без домыслов) → готовая договорённость СРАЗУ в чат
сотруднику (её можно переслать/скопировать) → дубль строкой в Google-таблицу.
"""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from app import keyboards as kb
from app.claude_answer import describe_error
from app.expenses import now_dubai
from app.i18n import t
from app.knowledge_service import KnowledgeService
from app.notify import alert_admin
from app.sheets import SheetsClient
from app.transcribe import Transcriber, voice_to_text
from app.users import UserRegistry
from config import Config

router = Router()

AGREEMENTS_SHEET_ENV = "GOOGLE_SHEET_AGREEMENTS"
AGREEMENTS_WORKSHEET = "Договорённости"


class AgreementStates(StatesGroup):
    project = State()
    voice = State()


def _ready(config: Config, sheets: SheetsClient | None) -> bool:
    return sheets is not None and bool(config.sheet_ids.get(AGREEMENTS_SHEET_ENV))


@router.message(F.text == kb.BTN_AGREEMENTS)
async def enter_agreements(
    message: Message,
    state: FSMContext,
    config: Config,
    sheets: SheetsClient | None,
    users: UserRegistry,
) -> None:
    lang = users.get_lang(message.from_user.id)
    if not _ready(config, sheets):
        await message.answer(t("agr_not_configured", lang))
        return
    await state.set_state(AgreementStates.project)
    await message.answer(t("agr_ask_project", lang), reply_markup=kb.cancel_menu())


@router.message(AgreementStates.project, F.text == kb.BTN_CANCEL)
@router.message(AgreementStates.voice, F.text == kb.BTN_CANCEL)
async def cancel(
    message: Message, state: FSMContext, config: Config, users: UserRegistry
) -> None:
    await state.clear()
    lang = users.get_lang(message.from_user.id)
    await message.answer(
        t("cancelled", lang),
        reply_markup=kb.main_menu(config.is_admin(message.from_user.id)),
    )


@router.message(AgreementStates.project, F.text)
async def get_project(
    message: Message, state: FSMContext, users: UserRegistry
) -> None:
    lang = users.get_lang(message.from_user.id)
    project = message.text.strip()
    if not project:  # на всякий случай: пустое — спрашиваем снова
        await message.answer(t("agr_ask_project", lang), reply_markup=kb.cancel_menu())
        return
    await state.update_data(project=project)
    await state.set_state(AgreementStates.voice)
    await message.answer(t("agr_ask_voice", lang), reply_markup=kb.cancel_menu())


@router.message(AgreementStates.voice, F.voice | F.text)
async def get_notes(
    message: Message,
    state: FSMContext,
    config: Config,
    sheets: SheetsClient | None,
    users: UserRegistry,
    knowledge: KnowledgeService,
    transcriber: Transcriber,
) -> None:
    lang = users.get_lang(message.from_user.id)
    is_admin = config.is_admin(message.from_user.id)
    data = await state.get_data()
    project = data.get("project", "")
    await state.clear()

    sheet_id = config.sheet_ids.get(AGREEMENTS_SHEET_ENV)
    if not _ready(config, sheets) or knowledge.answerer is None:
        await message.answer(
            t("agr_not_configured", lang), reply_markup=kb.main_menu(is_admin)
        )
        return

    await message.answer(t("agr_processing", lang))
    await message.bot.send_chat_action(message.chat.id, "typing")

    if message.voice:
        try:
            transcript, detected = await voice_to_text(
                message.bot, message.voice, transcriber
            )
        except Exception as err:  # noqa: BLE001
            logging.exception("Ошибка распознавания голосового")
            await alert_admin(
                message.bot,
                config,
                "⚠️ <b>Договорённости: не удалось распознать голосовое</b>\n"
                f"Причина: {html.escape(f'{type(err).__name__}: {err}'[:500])}",
            )
            await message.answer(t("agr_error", lang), reply_markup=kb.main_menu(is_admin))
            return
    else:
        transcript, detected = (message.text or "").strip(), lang

    if not transcript:
        await message.answer(t("agr_error", lang), reply_markup=kb.main_menu(is_admin))
        return

    # Оформление через Claude. Если Claude недоступен — фиксируем расшифровку
    # как есть, чтобы договорённость не потерялась.
    structured = transcript
    claude_problem = ""
    try:
        structured = (
            await knowledge.answerer.structure_notes(transcript, detected or lang)
            or transcript
        )
    except Exception as err:  # noqa: BLE001
        logging.exception("Договорённости: Claude не смог оформить текст")
        claude_problem = describe_error(err)

    now = now_dubai().strftime("%d.%m.%Y %H:%M")
    name = message.from_user.full_name

    # 1) Сразу присылаем готовую договорённость сотруднику — её можно переслать
    #    или скопировать во внутренний чат.
    await _send_agreement(message, project, now, name, structured, bool(claude_problem), lang)

    # 2) Дублируем в таблицу (как раньше).
    header = ["Дата", "Сотрудник", "Проект", "Расшифровка"]
    row = [now, name, project, structured]
    try:
        await asyncio.to_thread(
            sheets.append_row, sheet_id, AGREEMENTS_WORKSHEET, header, row
        )
    except Exception as err:  # noqa: BLE001
        # Таблица недоступна — договорённость не теряем: целиком отправляем админу.
        logging.exception("Ошибка сохранения договорённостей")
        await alert_admin(
            message.bot,
            config,
            "⚠️ <b>Договорённость не записалась в таблицу</b>\n"
            f"Причина: {html.escape(sheets.explain_error(err))}\n\n"
            "Вот она целиком, чтобы не потерялась 👇",
            f"🕒 {now}\n👤 {name}\n📁 Проект: {project}\n\n{structured}",
        )
        await message.answer(t("agr_saved_backup", lang), reply_markup=kb.main_menu(is_admin))
        return

    await message.answer(t("agr_saved", lang), reply_markup=kb.main_menu(is_admin))

    if claude_problem:
        await alert_admin(
            message.bot,
            config,
            "⚠️ Claude не смог оформить договорённость — сотруднику и в таблицу ушла "
            f"расшифровка как есть.\nПричина: {html.escape(claude_problem)}",
        )

    # Короткое уведомление администратору (только ему, от этого же бота).
    if config.admin_id and message.from_user.id != config.admin_id:
        try:
            await message.bot.send_message(
                config.admin_id,
                "🤝 Сотрудник оставил новую договорённость с клиентом.",
            )
        except Exception:  # noqa: BLE001
            logging.warning("Не удалось отправить уведомление админу о договорённости")


async def _send_agreement(
    message: Message, project: str, now: str, name: str, text: str, raw: bool, lang: str
) -> None:
    """Готовая договорённость сотруднику — одним сообщением (длинную режем на части)."""
    head = (
        f"🤝 <b>{t('agr_result_title', lang)}</b>\n"
        f"📁 {t('agr_result_project', lang)}: {html.escape(project)}\n"
        f"🕒 {now}\n"
        f"👤 {html.escape(name)}\n\n"
    )
    if raw:
        head += f"<i>{t('agr_result_raw', lang)}</i>\n\n"
    body = html.escape(text)
    parts, chunk = [], head
    for line in body.split("\n"):
        while len(line) > 3800:  # очень длинная строка без переносов
            parts.append(chunk)
            chunk, line = line[:3800], line[3800:]
        if len(chunk) + len(line) + 1 > 3900:
            parts.append(chunk)
            chunk = ""
        chunk += line + "\n"
    parts.append(chunk)
    for part in parts:
        if part.strip():
            await message.answer(part)


@router.message(AgreementStates.voice)
async def not_a_voice(message: Message, users: UserRegistry) -> None:
    lang = users.get_lang(message.from_user.id)
    await message.answer(t("agr_need_voice", lang), reply_markup=kb.cancel_menu())
