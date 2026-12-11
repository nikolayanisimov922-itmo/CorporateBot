"""Утренний дайджест руководителей: общие правила для всех блоков.

Номер проекта, тип по окончанию номера, проекты США, короткое название,
порядок сортировки, рабочие дни (пн–сб).
"""
from __future__ import annotations

import datetime as dt
import html
import re

e = html.escape

# Клиентский проект: «365-02 …», «238/242-04 …», «US115-02 …».
NUMBER_RE = re.compile(r"^\s*((?:US)?\d{2,4}(?:/\d{2,4})?-0\d)", re.IGNORECASE)
# Старые американские проекты без префикса US.
OLD_US = {"297-02", "307-02", "326-02", "331-02", "344-02", "355-02", "362-02"}
# Адрес в США: New York / NY / USA или «код штата + индекс» (NJ 07302).
US_ADDRESS_RE = re.compile(r"\bNew York\b|\bNY\b|\bUSA\b|\b[A-Z]{2}\s+\d{5}\b")

TYPE_RU = {"2": "дизайн", "3": "комплектация", "4": "под ключ"}

US, UAE = "us", "uae"


def project_number(name: str) -> str | None:
    m = NUMBER_RE.match(str(name or ""))
    return m.group(1).upper() if m else None


def project_type(number: str) -> str:
    return TYPE_RU.get(number[-1:], "проект")


def is_us(number: str, name: str = "") -> bool:
    n = number.upper()
    return n.startswith("US") or n in OLD_US or bool(US_ADDRESS_RE.search(name or ""))


def short_name(name: str, number: str | None = None) -> str:
    """«364-02 Valencia 2, The Villa, Mr X» → «Valencia 2 The» (2–3 слова, без клиента)."""
    s = str(name or "").strip()
    num = number or project_number(s)
    if num and s.upper().startswith(num.upper()):
        s = s[len(num):]
    s = s.lstrip(" _-—:").split(",")[0]
    words = s.split()
    return " ".join(words[:3])


def title(number: str, name: str) -> str:
    sn = short_name(name, number)
    return f"{number} {sn}".strip()


def sort_key(number: str, us_first: bool = False, name: str = "") -> tuple:
    digits = [int(x) for x in re.findall(r"\d+", number)] or [0]
    market = 0 if (us_first and is_us(number, name)) else 1
    return (market, digits)


def first_name(full: str | None) -> str:
    """«Polina Ivanova» → «Polina»; «zhdanova.p@ivanogienko.work» → «Zhdanova»."""
    full = (full or "").strip()
    if "@" in full:
        full = full.split("@")[0].split(".")[0].capitalize()
    return full.split()[0] if full else ""


def working_days_between(start: dt.date, end: dt.date) -> int:
    """Сколько рабочих дней (пн–сб) прошло после start до end включительно."""
    if end <= start:
        return 0
    n, d = 0, start
    while d < end:
        d += dt.timedelta(days=1)
        if d.weekday() != 6:
            n += 1
    return n


def days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def fmt_ddmm(d: dt.date | str | None) -> str:
    if isinstance(d, str):
        try:
            d = dt.date.fromisoformat(d[:10])
        except ValueError:
            return d
    return d.strftime("%d.%m") if d else "—"
