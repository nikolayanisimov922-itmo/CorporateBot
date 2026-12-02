"""Уведомления о готовых транскриптах встреч (tl;dv → Google-таблица → Telegram).

Таблица «Транскрибация встреч» (ID — MEETINGS_SHEET_ID в .env) заполняется
Apps Script'ом из tl;dv. Бот раз в 5 минут читает лист «Все встречи», шлёт
организатору встречи сообщение (summary + ссылка на документ с транскриптом)
и ставит отметку в колонку H. Боту нужен доступ «Редактор».

Лист «Все встречи»: A Meeting ID · B Дата · C Встреча · D Email организатора ·
E Сотрудник · F Summary · G Транскрипт (ссылка на Google-документ) ·
H Telegram отправлено.
Лист «Сотрудники»: A Имя · B Email · C Таблица · D Telegram ID (число или @ник).

Все функции здесь — без сети; чтение/запись таблицы — в handlers/meetings.py.
"""
from __future__ import annotations

import json
import logging
import pathlib
from dataclasses import dataclass

from app.expenses import now_dubai

MEETINGS_WS = "Все встречи"
EMPLOYEES_WS = "Сотрудники"
NOT_LEADERS = "не руководители"  # в колонке E — организатор не из списка

MARK_NO_TG = "нет Telegram ID"
MARK_NOT_DELIVERED = "не доставлено: не нажал /start в боте"
MARK_BEFORE_START = "до запуска бота"

TG_LIMIT = 4096
SAFETY = 16  # запас под возможные расхождения в подсчёте символов


@dataclass
class Meeting:
    row: int  # номер строки в таблице (1 — заголовок)
    meeting_id: str
    date: str
    title: str
    email: str
    employee: str
    summary: str
    link: str
    sent: str

    @property
    def for_nikolay(self) -> bool:
        return self.employee.strip().casefold() == NOT_LEADERS


def _cell(row: list, i: int) -> str:
    return str(row[i]).strip() if i < len(row) and row[i] is not None else ""


def parse_meetings(rows: list[list]) -> list[Meeting]:
    out = []
    for n, r in enumerate(rows[1:], start=2):
        mid = _cell(r, 0)
        if not mid:
            continue
        out.append(Meeting(
            row=n, meeting_id=mid, date=_cell(r, 1), title=_cell(r, 2), email=_cell(r, 3),
            employee=_cell(r, 4), summary=_cell(r, 5), link=_cell(r, 6), sent=_cell(r, 7),
        ))
    return out


def parse_employees(rows: list[list]) -> dict[str, tuple[str, str]]:
    """{email в нижнем регистре: (имя, Telegram ID как есть)}."""
    out = {}
    for r in rows[1:]:
        email = _cell(r, 1).casefold()
        if email:
            out[email] = (_cell(r, 0), _cell(r, 3))
    return out


def resolve_tg(raw: str, users) -> int | None:
    """Telegram ID из ячейки: «123456789», «123456789.0» или «@ник» (через реестр бота)."""
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("@") or not s.replace(".0", "").lstrip("-").isdigit():
        return users.find_by_username(s) if users is not None else None
    try:
        return int(float(s))
    except ValueError:
        return None


def _u16(s: str) -> int:
    """Длина так, как её считает Telegram (UTF-16: эмодзи = 2)."""
    return len(s.encode("utf-16-le")) // 2


def _cut_u16(s: str, limit: int) -> str:
    out, n = [], 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if n + w > limit:
            break
        out.append(ch)
        n += w
    return "".join(out)


def build_message(m: Meeting, organizer_note: bool = False) -> str:
    """Текст уведомления. Длинное summary обрезается, ссылка остаётся в конце всегда."""
    head = f"Встреча «{m.title}» от {m.date} обработана"
    if organizer_note:
        head += f"\nОрганизатор: {m.email or '—'} (не из списка руководителей)"
    tail = f"\n\nПолный транскрипт\n{m.link}"
    summary = m.summary or "(summary пустое)"
    room = TG_LIMIT - SAFETY - _u16(head) - _u16("\n\n") - _u16(tail)
    if _u16(summary) > room:
        summary = _cut_u16(summary, max(room - 1, 0)).rstrip() + "…"
    return f"{head}\n\n{summary}{tail}"


# --- локальная память: что уже отправлено (на случай, если отметка в H не записалась) ---

STORE_FILE = pathlib.Path("data") / "meetings.json"


class MeetingStore:
    def __init__(self, path: pathlib.Path = STORE_FILE) -> None:
        self.path = path
        self._data: dict = {"initialized": [], "sent": {}}
        if path.exists():
            try:
                self._data.update(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                logging.warning("Не удалось прочитать %s — начинаю заново.", path)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(exist_ok=True)
            self.path.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            logging.exception("Не удалось сохранить %s", self.path)

    def initialized(self, sheet_id: str) -> bool:
        return sheet_id in self._data["initialized"]

    def mark_initialized(self, sheet_id: str) -> None:
        self._data["initialized"].append(sheet_id)
        self._save()

    def sent_mark(self, meeting_id: str) -> str | None:
        """Отметка, которую уже надо было поставить в H (если запись в таблицу не удалась)."""
        return self._data["sent"].get(meeting_id)

    def remember(self, meeting_id: str, mark: str) -> None:
        self._data["sent"][meeting_id] = mark
        if len(self._data["sent"]) > 2000:  # не копим бесконечно
            for k in list(self._data["sent"])[:-2000]:
                del self._data["sent"][k]
        self._save()


def sent_stamp() -> str:
    return now_dubai().strftime("%d.%m.%Y %H:%M")
