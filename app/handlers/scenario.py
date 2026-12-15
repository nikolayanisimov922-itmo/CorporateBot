"""«🎬 Сценарий ролика» — генератор сценариев Reels для маркетинга.

Кнопка → маркетолог голосом или текстом рассказывает, что нужно → бот разбирает
запрос, читает проект на Google Диске (паспорт), коротко пересказывает понятое,
предупреждает о проблемах, предлагает акценты и задаёт наводящие вопросы → кнопки
аккаунт / цель / подача / акценты → «Создать сценарии» → (тренды при виральной
подаче) → три варианта → правки, «сделать виральнее», «переделать вариант».
Доступ: SCENARIO_ALLOWED_IDS + админ.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass, field

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import keyboards as kb
from app import scenario_drive as drive
from app import scenario_kb as skb
from app.claude_answer import describe_error
from app.notify import alert_admin
from app.scenario_engine import Engine, renumber, split_variants
from app.transcribe import voice_to_text
from app.wa_monitor import split_lines

router = Router()
CB = "sc"

ACCOUNTS = [("ivan", "Иван"), ("io_design_world", "IO Design World")]
GOALS = [("followers", "Подписки"), ("saves", "Сохранения"), ("leads", "Заявки"), ("mixed", "Микс")]
TONES = [("calm", "Спокойная"), ("balanced", "Баланс"), ("viral", "Виральная")]

INTRO = (
    "🎬 <b>Сценарий ролика</b>\n\n"
    "Расскажите голосом или текстом, какой ролик нужен. Чем больше вводных, тем точнее сценарий:\n"
    "• <b>проект</b> — номер или название (или тема без проекта, например гарантия, процесс)\n"
    "• <b>аккаунт</b> — Иван или IO Design World\n"
    "• <b>цель</b> — подписки, сохранения или заявки\n"
    "• <b>подача</b> — спокойная и экспертная или виральная\n"
    "• <b>что подчеркнуть</b> — сроки, кухня, бюджет, планировка, страна…\n"
    "• <b>что уже снято</b> или можно снять, снимается ли Иван в кадре\n"
    "• <b>длительность</b> и <b>референс</b> — ссылка на рилс, который нравится\n\n"
    "Чего не хватит — я спрошу."
)


class ScenarioState(StatesGroup):
    chat = State()


@dataclass
class Sess:
    request: dict = field(default_factory=dict)
    passport: str | None = None
    meta: dict = field(default_factory=dict)
    suggestions: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)  # найдено несколько проектов — ждём выбора
    project_key: str | None = None  # номер проекта, по которому загружен паспорт
    warned_for: str | None = "-"  # по какому проекту уже показали предупреждения (не повторяем)
    rounds: int = 0  # ответов на рассказ человека: вопросы — только в 1-м (2-й раз после стартового текста)
    chosen: set[int] = field(default_factory=set)
    variants: list[str] = field(default_factory=list)
    trends: str | None = None
    history: skb.History | None = None
    busy: bool = False
    waiting: str = ""  # "" | "edit"
    target: int = 0  # 0 — все варианты


_sessions: dict[int, Sess] = {}


def allowed(config, uid: int) -> bool:
    return uid in config.scenario_ids or config.is_admin(uid)


def _engine(config, knowledge) -> Engine:
    return Engine(knowledge.answerer, config.scenario_model, config.scenario_web_search_tool)


async def _send_plain(message: Message, text: str, markup=None) -> None:
    parts = split_lines(text, 3900) or ["—"]
    for i, p in enumerate(parts):
        await message.answer(p, parse_mode=None, disable_web_page_preview=True,
                             reply_markup=markup if i == len(parts) - 1 else None)


class Status:
    """Одно сообщение со статусом, которое обновляется по шагам."""

    def __init__(self, message: Message) -> None:
        self.message = message
        self.msg: Message | None = None

    async def __call__(self, text: str) -> None:
        try:
            if self.msg is None:
                self.msg = await self.message.answer(text)
            else:
                await self.msg.edit_text(text)
        except TelegramBadRequest:
            pass


# --- вход ---------------------------------------------------------------------------------------

@router.message(F.text == kb.BTN_SCENARIO)
async def start(message: Message, state: FSMContext, config) -> None:
    uid = message.from_user.id
    if not allowed(config, uid):
        await message.answer("⛔ Раздел «Сценарий ролика» доступен только маркетингу. Обратитесь к Николаю @Nikolay_ioio.")
        return
    _sessions[uid] = Sess()
    await state.set_state(ScenarioState.chat)
    await message.answer(INTRO, reply_markup=kb.scenario_menu())


@router.message(ScenarioState.chat, F.text == kb.BTN_SCENARIO_EXIT)
async def leave(message: Message, state: FSMContext, config) -> None:
    _sessions.pop(message.from_user.id, None)
    await state.clear()
    await message.answer("Готово.", reply_markup=kb.main_menu(config.is_admin(message.from_user.id)))


@router.message(ScenarioState.chat, F.text | F.voice)
async def on_input(message: Message, state: FSMContext, config, knowledge, transcriber) -> None:
    uid = message.from_user.id
    s = _sessions.get(uid)
    if s is None or not allowed(config, uid):
        await state.clear()
        return
    if s.busy:
        await message.answer("⏳ Ещё работаю над прошлым шагом — секунду.")
        return
    text = message.text or ""
    if message.voice:
        try:
            text, _ = await voice_to_text(message.bot, message.voice, transcriber)
        except Exception:  # noqa: BLE001
            logging.exception("Сценарии: не распознал голосовое")
            text = ""
        if not text:
            await message.answer("Не расслышал — повторите или напишите текстом.")
            return
        await message.answer(f"🎙 <i>{html.escape(text)}</i>")
    s.busy = True
    try:
        if s.waiting == "edit" or s.variants:
            await _apply_edit(message, s, text, config, knowledge)
        else:
            await _understand(message, s, text, config, knowledge, transcriber)
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: ошибка")
        await message.answer("😕 Не получилось — попробуйте ещё раз. Запрос сохранён.")
        await alert_admin(message.bot, config, "⚠️ Сценарии: " + html.escape(describe_error(err)))
    finally:
        s.busy = False


# --- разбор запроса и уточнение -----------------------------------------------------------------

async def _understand(message: Message, s: Sess, text: str, config, knowledge, transcriber) -> None:
    eng = _engine(config, knowledge)
    status = Status(message)
    await status("⏳ Разбираю запрос…")
    prev = (s.request.get("project_number"), s.request.get("project_hint"))
    s.request = await eng.parse(text, s.request or None)
    number = drive.normalize_number(s.request.get("project_number"))
    hint = s.request.get("project_hint")
    hint = hint if hint and str(hint).lower() != "null" else None
    if (number or hint) and ((number, hint) != prev or s.passport is None):
        found = await _find(number, hint, s, status, config)
        if found is None:
            return  # показали кнопки выбора проекта — ждём нажатия
        if found:
            await _load_passport(found, s, status, config, eng, transcriber)
    await _clarify(message, s, status, eng, text, message.from_user.id)


async def _find(number, hint, s: Sess, status: Status, config) -> dict | None | bool:
    """Папка проекта: dict — найдена; False — не нашли; None — несколько, показали выбор."""
    await status("📂 Ищу проект на Google Диске…")
    try:
        roots = await asyncio.to_thread(lambda: drive.find_projects(drive.service(config.scenario_google_token),
                                                                    number, hint))
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: Google Диск недоступен")
        s.passport, s.meta = None, {"error": f"Google Диск недоступен: {err}"}
        return False
    if not roots:
        what = f"с номером {number}" if number else f"со словами «{hint}» в названии"
        s.passport, s.meta = None, {"error": f"Проект {what} на Диске не найден. Назовите номер проекта "
                                              f"или другой кусок названия."}
        return False
    if len(roots) == 1:
        return roots[0]
    s.candidates = roots
    await status("Нашёл несколько подходящих проектов — какой нужен?")
    if status.msg:
        try:
            await status.msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=r["name"][:60], callback_data=f"{CB}:pj:{i}")]
                for i, r in enumerate(roots)]))
        except TelegramBadRequest:
            pass
    return None


async def _clarify(message: Message, s: Sess, status: Status, eng: Engine, text: str, user_id: int) -> None:
    if s.history is None:
        s.history = skb.History(user_id, s.request.get("project_number"))
    s.history.add("request", text=text, parsed=s.request)
    s.rounds += 1
    await status("💡 Готовлю уточнения…" if s.rounds == 1 else "💡 Учитываю дополнение…")
    res = await eng.clarify(s.request, s.passport, s.rounds)
    new = [str(a) for a in (res.get("suggested_accents") or [])][:6]
    if s.rounds == 1 or (new and not s.suggestions):
        s.suggestions, s.chosen = new, set()
    # После первого раунда акценты и отмеченные галочки не сбрасываем — кнопки остаются прежними.
    warn = ""
    if s.warned_for != (s.project_key or s.meta.get("error")):  # по этому проекту ещё не предупреждали
        warn = _warnings(s)
        s.warned_for = s.project_key or s.meta.get("error")
    msg = (warn + "\n\n" if warn else "") + (res.get("message") or "")
    if status.msg:
        try:
            await status.msg.delete()
        except TelegramBadRequest:
            pass
    await _send_plain(message, msg, _choice_kb(s))


async def _load_passport(root: dict, s: Sess, status: Status, config, eng: Engine, transcriber) -> None:
    number = drive.root_number(root)
    s.request["project_number"] = number  # дальше — история, хуки, паспорт — по номеру папки
    s.project_key = number
    token = config.scenario_google_token
    try:
        fp = await asyncio.to_thread(lambda: drive.fingerprint(drive.service(token), root))
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: Google Диск недоступен")
        s.passport, s.meta = None, {"error": f"Google Диск недоступен: {err}"}
        return
    cached, meta = skb.load_passport(number)
    if cached and meta.get("fingerprint") == fp:
        s.passport, s.meta = cached, meta
        return
    await status(f"📂 Читаю проект {number} на Диске: бриф, альбом, рендеры, фото. Это займёт несколько минут…")
    try:
        materials = await asyncio.to_thread(lambda: drive.collect(drive.service(token), root, transcriber))
        await status("🧾 Собираю паспорт проекта…")
        passport = await eng.passport(materials)
        meta = {"fingerprint": fp, "flags": materials.flags, "root": root["name"],
                "root_link": drive.folder_link(root["id"])}
        skb.save_passport(number, passport, meta)
        s.passport, s.meta = passport, meta
    finally:
        await asyncio.to_thread(drive.cleanup, number)


def _warnings(s: Sess) -> str:
    out = []
    if s.meta.get("error"):
        out.append("⚠️ " + s.meta["error"])
    flags = s.meta.get("flags") or {}
    if flags.get("termination"):
        out.append("⚠️ Договор по проекту расторгнут — в кейс такие проекты не идут. Можно сделать ролик на тему без кейса.")
    if s.passport is not None and not flags.get("renders"):
        out.append("⚠️ Рендеров по проекту нет — для кейса мало материала.")
    return "\n".join(out)


def _mark(on: bool, text: str) -> str:
    return ("✅ " if on else "") + text


def _choice_kb(s: Sess) -> InlineKeyboardMarkup:
    r = s.request
    rows = [
        [InlineKeyboardButton(text=_mark(r.get("account") == k, v), callback_data=f"{CB}:a:{k}") for k, v in ACCOUNTS],
        [InlineKeyboardButton(text=_mark(r.get("goal") == k, v), callback_data=f"{CB}:g:{k}") for k, v in GOALS],
        [InlineKeyboardButton(text=_mark(r.get("tone") == k, v), callback_data=f"{CB}:t:{k}") for k, v in TONES],
    ]
    for i, acc in enumerate(s.suggestions):
        rows.append([InlineKeyboardButton(text=("☑️ " if i in s.chosen else "⬜ ") + acc[:55],
                                          callback_data=f"{CB}:x:{i}")])
    rows.append([InlineKeyboardButton(text="🎬 Создать сценарии", callback_data=f"{CB}:go")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith(f"{CB}:pj:"))
async def on_pick_project(callback: CallbackQuery, config, knowledge, transcriber) -> None:
    """Выбор проекта, если по куску названия нашлось несколько."""
    s = _sessions.get(callback.from_user.id)
    i = int(callback.data.rsplit(":", 1)[1])
    if s is None or i >= len(s.candidates) or s.busy:
        await callback.answer("Начните заново: «🎬 Сценарий ролика»", show_alert=True)
        return
    await callback.answer()
    root = s.candidates[i]
    s.candidates = []
    s.busy = True
    try:
        try:
            await callback.message.edit_text(f"✅ Проект: {root['name']}")
        except TelegramBadRequest:
            pass
        eng = _engine(config, knowledge)
        status = Status(callback.message)
        await _load_passport(root, s, status, config, eng, transcriber)
        await _clarify(callback.message, s, status, eng, f"[выбран проект {root['name']}]", callback.from_user.id)
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: ошибка после выбора проекта")
        await callback.message.answer("😕 Не получилось — попробуйте ещё раз.")
        await alert_admin(callback.bot, config, "⚠️ Сценарии: " + html.escape(describe_error(err)))
    finally:
        s.busy = False


@router.callback_query(F.data.regexp(rf"^{CB}:(a|g|t|x):"))
async def on_choice(callback: CallbackQuery) -> None:
    s = _sessions.get(callback.from_user.id)
    if s is None:
        await callback.answer("Начните заново: «🎬 Сценарий ролика»", show_alert=True)
        return
    _, kind, val = callback.data.split(":", 2)
    if kind == "x":
        i = int(val)
        if i >= len(s.suggestions):  # кнопка из старого сообщения — список акцентов уже обновился
            await callback.answer("Этот список акцентов устарел — используйте последнее сообщение", show_alert=True)
            return
        s.chosen.symmetric_difference_update({i})
    else:
        s.request[{"a": "account", "g": "goal", "t": "tone"}[kind]] = val
        s.request["missing"] = [m for m in s.request.get("missing") or []
                                if m != {"a": "account", "g": "goal", "t": "tone"}[kind]]
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=_choice_kb(s))
    except TelegramBadRequest:
        pass


# --- генерация --------------------------------------------------------------------------------

@router.callback_query(F.data == f"{CB}:go")
async def on_go(callback: CallbackQuery, config, knowledge) -> None:
    uid = callback.from_user.id
    s = _sessions.get(uid)
    if s is None or not allowed(config, uid):
        await callback.answer("Начните заново: «🎬 Сценарий ролика»", show_alert=True)
        return
    if s.busy:
        await callback.answer("⏳ Уже работаю…")
        return
    if not s.request:
        await callback.answer("Сначала расскажите, какой ролик нужен", show_alert=True)
        return
    if s.request.get("account") not in dict(ACCOUNTS):
        await callback.answer("Выберите аккаунт: Иван или IO Design World", show_alert=True)
        return
    await callback.answer()
    s.request["goal"] = s.request.get("goal") if s.request.get("goal") in dict(GOALS) else "mixed"
    s.request["tone"] = s.request.get("tone") if s.request.get("tone") in dict(TONES) else "balanced"
    s.request["accents"] = list(dict.fromkeys((s.request.get("accents") or []) + [s.suggestions[i] for i in sorted(s.chosen) if i < len(s.suggestions)]))
    s.busy = True
    msg = callback.message
    try:
        await _generate(msg, s, config, knowledge)
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: генерация упала")
        await msg.answer("😕 Не получилось написать сценарии. Нажмите «🎬 Создать сценарии» ещё раз — запрос сохранён.")
        await alert_admin(msg.bot, config, "⚠️ Сценарии (генерация): " + html.escape(describe_error(err)))
    finally:
        s.busy = False


async def _generate(message: Message, s: Sess, config, knowledge) -> None:
    eng = _engine(config, knowledge)
    status = Status(message)
    s.trends = None
    if s.request.get("tone") == "viral":
        await status("🔎 Смотрю тренды…")
        try:
            s.trends = await eng.trends(s.request, s.passport)
        except Exception:  # noqa: BLE001
            logging.exception("Сценарии: поиск трендов не сработал — пишу без него")
    await status("✍️ Пишу сценарии…")
    variants, ok = await eng.write(s.request, s.passport, s.trends, status)
    s.variants = variants
    s.waiting, s.target = "", 0
    if s.history:
        s.history.add("generated", request=s.request, variants=variants, check_ok=ok, trends=s.trends)
    if status.msg:
        try:
            await status.msg.delete()
        except TelegramBadRequest:
            pass
    if not ok:
        await message.answer("⚠️ Проверка нашла замечания и после двух кругов — посмотрите варианты внимательно.")
    await _deliver(message, s)


def _after_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Внести правки", callback_data=f"{CB}:ed")],
        [InlineKeyboardButton(text="🔥 Сделать виральнее", callback_data=f"{CB}:vir")],
        [InlineKeyboardButton(text="🔄 Переделать вариант", callback_data=f"{CB}:redo")],
    ])


async def _deliver(message: Message, s: Sess, only: list[int] | None = None) -> None:
    idx = only or list(range(1, len(s.variants) + 1))
    for k, n in enumerate(idx):
        await _send_plain(message, s.variants[n - 1], _after_kb() if k == len(idx) - 1 else None)


# --- правки ----------------------------------------------------------------------------------------

def _num_kb(prefix: str, with_all: bool) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(text=str(i), callback_data=f"{CB}:{prefix}:{i}") for i in (1, 2, 3)]
    if with_all:
        btns.append(InlineKeyboardButton(text="Все", callback_data=f"{CB}:{prefix}:0"))
    return InlineKeyboardMarkup(inline_keyboard=[btns])


@router.callback_query(F.data == f"{CB}:ed")
async def on_edit(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.answer("Какой вариант править?", reply_markup=_num_kb("en", True))


@router.callback_query(F.data.startswith(f"{CB}:en:"))
async def on_edit_target(callback: CallbackQuery) -> None:
    s = _sessions.get(callback.from_user.id)
    if s is None or not s.variants:
        await callback.answer("Начните заново: «🎬 Сценарий ролика»", show_alert=True)
        return
    s.target = int(callback.data.rsplit(":", 1)[1])
    s.waiting = "edit"
    await callback.answer()
    which = "все варианты" if s.target == 0 else f"вариант {s.target}"
    await callback.message.answer(f"Напишите или скажите голосом, что изменить ({which}). "
                                  "Например: «сделай хук короче», «убери упоминание бюджета».")


async def _apply_edit(message: Message, s: Sess, instruction: str, config, knowledge, trends: str | None = None) -> None:
    eng = _engine(config, knowledge)
    status = Status(message)
    await status("✍️ Вношу правки…")
    target = s.target if s.waiting == "edit" else 0
    current = s.variants[target - 1] if target else "\n\n=====\n\n".join(s.variants)
    out = await eng.edit(current, instruction, s.request, s.passport, trends or s.trends)
    new = split_variants(out)
    if target and new:
        s.variants[target - 1] = renumber(new[0], target)
        changed = [target]
    elif len(new) >= len(s.variants):
        s.variants = new[:3]
        changed = list(range(1, len(s.variants) + 1))
    elif new:  # правка «для всех», но Claude вернул один вариант — определяем по номеру
        changed = []
        for v in new:
            m = re.match(r"\s*Вариант\s+(\d)", v)
            if m and 1 <= int(m.group(1)) <= len(s.variants):
                s.variants[int(m.group(1)) - 1] = v
                changed.append(int(m.group(1)))
    else:
        changed = []
    s.waiting, s.target = "", 0
    if s.history:
        s.history.add("edit", instruction=instruction, target=target, variants=s.variants)
    if status.msg:
        try:
            await status.msg.delete()
        except TelegramBadRequest:
            pass
    if not changed:
        await message.answer("😕 Не получилось применить правку — попробуйте сформулировать иначе.")
        return
    await _deliver(message, s, changed)


@router.callback_query(F.data == f"{CB}:vir")
async def on_viral(callback: CallbackQuery, config, knowledge) -> None:
    s = _sessions.get(callback.from_user.id)
    if s is None or not s.variants or s.busy:
        await callback.answer("Подождите или начните заново" if s and s.busy else "Начните заново", show_alert=True)
        return
    await callback.answer()
    s.busy = True
    try:
        eng = _engine(config, knowledge)
        status = Status(callback.message)
        await status("🔎 Смотрю тренды…")
        s.request["tone"] = "viral"
        try:
            s.trends = await eng.trends(s.request, s.passport)
        except Exception:  # noqa: BLE001
            logging.exception("Сценарии: тренды не нашлись")
        if status.msg:
            try:
                await status.msg.delete()
            except TelegramBadRequest:
                pass
        s.waiting, s.target = "", 0
        await _apply_edit(callback.message, s, "Сделай подачу всех трёх вариантов виральнее с опорой на найденные "
                                               "тренды, не нарушая rules.md. Ссылки на тренды добавь в ИСТОЧНИКИ.",
                          config, knowledge, s.trends)
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: «виральнее» упало")
        await callback.message.answer("😕 Не получилось. Попробуйте ещё раз.")
        await alert_admin(callback.bot, config, "⚠️ Сценарии: " + html.escape(describe_error(err)))
    finally:
        s.busy = False


@router.callback_query(F.data == f"{CB}:redo")
async def on_redo(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.answer("Какой вариант переделать в другом формате?", reply_markup=_num_kb("rn", False))


@router.callback_query(F.data.startswith(f"{CB}:rn:"))
async def on_redo_n(callback: CallbackQuery, config, knowledge) -> None:
    s = _sessions.get(callback.from_user.id)
    n = int(callback.data.rsplit(":", 1)[1])
    if s is None or not s.variants or n > len(s.variants) or s.busy:
        await callback.answer("Подождите или начните заново", show_alert=True)
        return
    await callback.answer()
    s.busy = True
    try:
        status = Status(callback.message)
        await status(f"✍️ Переписываю вариант {n} в другом формате…")
        out = await _engine(config, knowledge).redo(n, s.variants, s.request, s.passport, s.trends)
        new = split_variants(out)
        if new:
            s.variants[n - 1] = renumber(new[0], n)
            if s.history:
                s.history.add("redo", variant=n, variants=s.variants)
        if status.msg:
            try:
                await status.msg.delete()
            except TelegramBadRequest:
                pass
        await _deliver(callback.message, s, [n])
    except Exception as err:  # noqa: BLE001
        logging.exception("Сценарии: переделка упала")
        await callback.message.answer("😕 Не получилось. Попробуйте ещё раз.")
        await alert_admin(callback.bot, config, "⚠️ Сценарии: " + html.escape(describe_error(err)))
    finally:
        s.busy = False


def dump_session(uid: int) -> str:  # для отладки
    s = _sessions.get(uid)
    return json.dumps(s.request if s else {}, ensure_ascii=False)
