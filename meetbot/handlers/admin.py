"""Админ (Николай): только /status. Встречи руководителей ему не показываются."""
from __future__ import annotations

import datetime as dt
import html
import logging
import subprocess

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from meetbot.access import IsAdmin
from meetbot.handlers.tldv_sample import cmd_tldv_sample
from meetbot.people_check import people_report, split_message
from meetbot.config import MANAGERS, ROOT, MeetConfig
from meetbot.timeutil import DUBAI, now_dubai

router = Router()
router.message.filter(IsAdmin())  # весь раздел — только для админа

STARTED_AT = now_dubai()


def _git_version() -> str:
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%h %ct"],
            cwd=ROOT, capture_output=True, text=True, timeout=5,
        )
        commit, ts = out.stdout.split()
        when = dt.datetime.fromtimestamp(int(ts), DUBAI)
        return f"{commit} от {when:%d.%m %H:%M} (Дубай)"
    except Exception:  # noqa: BLE001
        return "?"


def _uptime(now: dt.datetime) -> str:
    sec = int((now - STARTED_AT).total_seconds())
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return (f"{d} д " if d else "") + f"{h} ч {m} мин"


def status_text(config: MeetConfig, svc=None) -> str:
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
    from meetbot.config import SUBSCRIBERS

    if SUBSCRIBERS:
        lines += ["", "<b>Копии планёрок сотрудникам</b>:"]
        lines += [f"• {s.name} — {s.tg_id}: " + ", ".join(f"«{html.escape(t)}»" for t in s.series)
                  for s in SUBSCRIBERS]
    if svc is not None:
        from meetbot.db import parse_iso

        last = parse_iso(svc.db.get_state("last_cycle", "") or "")
        counts = svc.db.status_counts()
        names = {"sent": "отправлено", "new": "новые", "waiting_notes": "ждут summary tl;dv",
                 "skipped": "пропущено", "error": "ошибка"}
        lines += ["", "<b>Встречи</b>:",
                  "Последний цикл: " + (f"{last.astimezone(DUBAI):%d.%m %H:%M} (Дубай)" if last else "ещё не было"),
                  ", ".join(f"{names.get(k, k)}: {v}" for k, v in counts.items()) or "встреч пока нет"]
        copy = svc.db.get_state("admin_copy") or {}
        since = parse_iso(copy.get("since", "")) if isinstance(copy, dict) else None
        lines.append("Дубль (копии встреч и меню): " + (f"включены с {since.astimezone(DUBAI):%d.%m %H:%M} (выключить /copy_off)"
                                             if copy.get("on") and since else
                                             "включены (выключить /copy_off)" if copy.get("on") else
                                             "выключены (включить /copy_on)"))
        if svc.google is not None:
            lines.append("Google: " + ("подключён" if svc.google.configured else "нет ключа — вместо Google Doc ссылка tl;dv"))
        problems = svc.health.summary() if svc.health else []
        lines += ["", "<b>Сбои</b>: " + ("нет" if not problems else "")] + [f"⚠️ {html.escape(p)}" for p in problems]
        billing = getattr(svc, "billing", None)
        if billing is not None:
            lines.append(f"\nClaude за 30 дней: ≈ ${billing.spent(30):.2f}")
    return "\n".join(lines)


async def cmd_status(message: Message, config: MeetConfig, svc=None) -> None:
    await message.answer(status_text(config, svc), disable_web_page_preview=True)


async def cmd_google_check(message: Message, config: MeetConfig, svc=None) -> None:
    google = getattr(svc, "google", None)
    if google is None or not google.configured:
        await message.answer("Нет файла meetbot/google_token.json — Google не подключён.")
        return
    await message.answer("🔎 Проверяю Google…")
    try:
        lines = await google.check(config.drive_folder_id)
    except Exception as err:  # noqa: BLE001
        logging.exception("/google_check")
        await message.answer("❌ Google: " + html.escape(f"{err}"[:900]), disable_web_page_preview=True)
        return
    await message.answer("\n".join(lines))


async def cmd_people(message: Message, config: MeetConfig) -> None:
    if not config.asana_token:
        await message.answer("Не задан ASANA_TOKEN — справочник с Asana не сверить.")
        return
    await message.answer("🔎 Сверяю справочник с Asana…")
    try:
        text = await people_report(config.asana_token, config.asana_workspace)
    except Exception as err:  # noqa: BLE001
        logging.exception("/people")
        await message.answer("❌ Asana: " + html.escape(f"{type(err).__name__}: {err}"[:400]))
        return
    for part in split_message(text):
        await message.answer(part, disable_web_page_preview=True)


async def cmd_copy_on(message: Message, svc=None) -> None:
    from meetbot.db import iso, utcnow

    from meetbot.config import observer
    from meetbot.handlers import menu

    svc.db.set_state("admin_copy", {"on": True, "since": iso(utcnow())})
    await message.answer("✅ Режим дубля включён. Встречи Ивана и Александра будут приходить и вам "
                         "(с пометкой, кому ушли), напоминания перед встречами — тоже. Начиная со следующей встречи.")
    await menu.start(message, observer(message.from_user.id), svc)


async def cmd_copy_off(message: Message, svc=None) -> None:
    from aiogram.types import ReplyKeyboardRemove

    svc.db.set_state("admin_copy", {"on": False})
    await message.answer("⏹ Режим дубля выключен: копии встреч и меню убраны. Ивану и Александру всё "
                         "приходит как раньше.\nВключить снова: /copy_on", reply_markup=ReplyKeyboardRemove())


async def admin_start(message: Message, svc=None, manager=None) -> None:
    if manager is not None:  # режим дубля — то же приветствие и меню, что у руководителей
        from meetbot.handlers import menu

        await menu.start(message, manager, svc)
        return
    await message.answer(
        "Это бот встреч Ивана и Александра. Вам он присылает сообщения об ошибках "
        "и, если включено, копии встреч.\n"
        "/copy_on, /copy_off — дубль: встречи Ивана и Александра и то же меню (тестовый режим)\n"
        "/status — проверить, что бот работает\n"
        "/people — сверить справочник сотрудников с Asana и найти личные проекты\n"
        "/tldv_sample — образцы ответов tl;dv без личных данных\n"
        "/google_check — проверить Календарь и создание Google Docs"
    )


def build_router() -> Router:
    """Новый роутер на каждый Dispatcher (в тестах их несколько)."""
    router = Router()
    router.message.filter(IsAdmin())  # весь раздел — только для админа
    router.message.register(cmd_status, Command("status"))
    router.message.register(cmd_people, Command("people"))
    router.message.register(cmd_tldv_sample, Command("tldv_sample"))
    router.message.register(cmd_google_check, Command("google_check"))
    router.message.register(cmd_copy_on, Command("copy_on"))
    router.message.register(cmd_copy_off, Command("copy_off"))
    router.message.register(admin_start, CommandStart())
    return router
