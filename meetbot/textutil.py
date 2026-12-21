"""Мелкие помощники: время, названия, лимит Telegram, разбор JSON от ИИ."""
from __future__ import annotations

import datetime as dt
import json
import re
from zoneinfo import ZoneInfo

from app.meetings import _cut_u16, _u16  # noqa: F401 — общая логика корпоративного бота
from meetbot.timeutil import DUBAI

TG_LIMIT = 4096
SAFETY = 40
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def title_key(title: str) -> str:
    """Название без регистра, дат и номеров — для поиска серии встреч."""
    s = (title or "").casefold().replace("ё", "е")
    s = re.sub(r"\d+([./:-]\d+)*", " ", s)
    s = re.sub(r"[^\w]+", " ", s)
    return " ".join(w for w in s.split() if not w.isdigit())


def fmt_dt(t: dt.datetime | None, extra_tz: str = "") -> str:
    """«21.12.2026, 10:00 (Дубай)» + «/ 01:00 Нью-Йорк» для Ивана."""
    if t is None:
        return "время неизвестно"
    d = t.astimezone(DUBAI)
    out = f"{d:%d.%m.%Y, %H:%M} (Дубай)"
    if extra_tz:
        try:
            o = t.astimezone(ZoneInfo(extra_tz))
            city = "Нью-Йорк" if extra_tz == "America/New_York" else extra_tz
            day = "" if o.date() == d.date() else f"{o:%d.%m} "
            out += f" / {day}{o:%H:%M} {city}"
        except Exception:  # noqa: BLE001
            pass
    return out


def short_date(t: dt.datetime | None) -> str:
    return t.astimezone(DUBAI).strftime("%d.%m") if t else "?"


def add_workdays(start: dt.date, n: int) -> dt.date:
    d = start
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def parse_date(s: str) -> dt.date | None:
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def fit_message(head: str, body: str, tail: str) -> str:
    """head + body + tail в лимит Telegram; режется body, tail (ссылка) остаётся всегда."""
    room = TG_LIMIT - SAFETY - _u16(head) - _u16(tail)
    if _u16(body) > room:
        body = _cut_u16(body, max(room - 1, 0)).rstrip() + "…"
    return head + body + tail


def split_text(text: str, limit: int = 4000) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts or [""]


def extract_json(text: str):
    """Первый JSON-объект или массив из ответа ИИ (даже если вокруг есть текст или ```)."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        a, b = text.find(open_ch), text.rfind(close_ch)
        if a != -1 and b > a:
            try:
                return json.loads(text[a:b + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("ИИ вернул не JSON: " + text[:200])


_NUM = re.compile(r"(?<![\w])((?:US\s?)?\d{2,4})(?:\s?(-\s?0\d))?(?![\d])", re.IGNORECASE)
_LEAD_NUM = re.compile(r"^\s*((?:US\s?)?\d{2,4})(-0\d)?", re.IGNORECASE)


def norm_number(raw: str) -> str:
    """«379-02» → «379-02», «379» → «379», «us 112» → «US112». Пусто, если номера нет."""
    m = _NUM.search(raw or "")
    if not m:
        return ""
    base = m.group(1).upper().replace(" ", "")
    return base + (m.group(2).replace(" ", "") if m.group(2) else "")


def project_name_number(name: str) -> tuple[str, str]:
    """Номер в начале названия проекта Asana: («379», «379-02») или («», «»)."""
    m = _LEAD_NUM.match(name or "")
    if not m:
        return "", ""
    base = m.group(1).upper().replace(" ", "")
    return base, base + (m.group(2) or "")
