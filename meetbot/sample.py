"""Образцы ответов tl;dv без персональных данных (ТЗ, раздел 4, «первый шаг»).

Оставляем структуру: ключи, типы, даты, числа, короткие служебные значения (статусы),
id. Почты → user1@домен, остальной текст → «<текст, N симв.>». Длинные списки
сокращаем до 3 элементов с пометкой, сколько было.
"""
from __future__ import annotations

import re
from typing import Any

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ][\d:.]+)?(Z|[+-]\d{2}:?\d{2})?$")
_JS_DATE = re.compile(r"^[A-Z][a-z]{2} [A-Z][a-z]{2} \d{1,2} \d{4} \d{2}:\d{2}:\d{2} GMT[+-]\d{4}( \([^)]*\))?$")
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_ID = re.compile(r"^[0-9a-fA-F-]{8,}$|^[A-Za-z0-9_-]{16,40}$")
_ENUM = re.compile(r"^[a-z][a-z0-9_.-]{0,30}$")
_EMAIL = re.compile(r"^[^@\s]+@([^@\s]+)$")
_URL = re.compile(r"^https?://([^/\s]+)")

MAX_LIST = 3


class Sanitizer:
    def __init__(self) -> None:
        self.emails: dict[str, str] = {}

    def __call__(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, list):
            out = [self(v) for v in value[:MAX_LIST]]
            if len(value) > MAX_LIST:
                out.append(f"<… всего элементов: {len(value)}>")
            return out
        if isinstance(value, str):
            return self._str(value)
        return value  # числа, bool, None

    def _str(self, s: str) -> str:
        if not s or _DATE.match(s) or _JS_DATE.match(s) or _NUM.match(s) or _ENUM.match(s):
            return s
        m = _EMAIL.match(s)
        if m:
            if s.lower() not in self.emails:
                self.emails[s.lower()] = f"user{len(self.emails) + 1}@{m.group(1).lower()}"
            return self.emails[s.lower()]
        m = _URL.match(s)
        if m:
            return f"https://{m.group(1)}/<ссылка>"
        if _ID.match(s) and " " not in s:
            return s
        return f"<текст, {len(s)} симв.>"


def sanitize(data: Any) -> Any:
    return Sanitizer()(data)
