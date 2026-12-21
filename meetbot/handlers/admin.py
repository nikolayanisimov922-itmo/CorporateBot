"""Админ (Николай): только /status. Встречи руководителей ему не показываются."""
from __future__ import annotations

import datetime as dt
import subprocess

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from meetbot.access import IsAdmin
from meetbot.config import MANAGERS, ROOT, MeetConfig
from meetbot.timeutil import DUBAI, now_dubai

router = Router()
router.message.filter(IsAdmin())  # весь раздел — только для админа

STARTED_AT = now_dubai()


def _git_version() -> str:
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%h %cd", "--date=format:%d.%m %H:%M"],
            cwd=ROOT, capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() or "?"
    except Exception:  # noqa: BLE001
        return "?"


def _uptime(now: dt.datetime) -> str:
    sec = int((now - STARTED_AT).total_seconds())
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return (f"{d} д " if d else "") + f"{h} ч {m} мин"


def status_text(config: MeetConfig) -> str:
    now = now_dubai()
    lines = [
        "🤖 <b>Бот встреч — статус</b>",
        f"Работает с {STARTED_AT.astimezone(DUBAI):%d.%m %H:%M} (Дубай), {_uptime(now)}",
        f"Версия кода: {_git_version()}",
        "",
        "<b>Настройки</b> (✅ заполнено · ⬜ пусто):",
    ]
    lines += [f"{'✅' if ok else '⬜'} {name}" for name, ok in config.settings_report()]
    lines += ["", "<b>Руководители</b>:"]
    lines += [f"• {m.name} — {m.tg_id}, {m.email}" for m in MANAGERS]
    lines += ["", "Встречи, tl;dv и Google подключаются на следующих шагах."]
    return "\n".join(lines)


async def cmd_status(message: Message, config: MeetConfig) -> None:
    await message.answer(status_text(config), disable_web_page_preview=True)


async def admin_start(message: Message) -> None:
    await message.answer(
        "Это бот встреч Ивана и Александра. Вам он присылает только сообщения об ошибках.\n"
        "Команда /status — проверить, что бот работает."
    )


def build_router() -> Router:
    """Новый роутер на каждый Dispatcher (в тестах их несколько)."""
    router = Router()
    router.message.filter(IsAdmin())  # весь раздел — только для админа
    router.message.register(cmd_status, Command("status"))
    router.message.register(admin_start, CommandStart())
    return router
