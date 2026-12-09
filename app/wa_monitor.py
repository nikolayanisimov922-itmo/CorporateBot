"""«📊 Анализ чатов WhatsApp»: клиент сервиса wa-collector и хранилище.

Сервис wa-collector живёт на Mac mini отдельно (~/waha, Docker): собирает
сообщения проектных групп WhatsApp и по запросу делает отчёт через Claude.
Бот только вызывает его HTTP API (WA_MONITOR_URL, по умолчанию
http://127.0.0.1:8001) и НИЧЕГО не отправляет в WhatsApp.

  POST /analyze?hours=72&include_test=false[&force=true] → {"report": "...", ...}
  GET  /health → {"session_status": [{"session", "status": "WORKING"}], ...}
"""
from __future__ import annotations

import datetime as dt
import html
import json
import logging
import math
import pathlib
import re

import aiohttp

from app.expenses import now_dubai

ANALYZE_TIMEOUT = 300
HEALTH_TIMEOUT = 20
MIN_HOURS, MAX_HOURS, DEFAULT_HOURS = 1, 336, 72
TG_CHUNK = 4000


class WaMonitorError(Exception):
    """Сервис недоступен или ответил ошибкой."""


async def analyze(base_url: str, hours: int, force: bool = False) -> dict:
    params = {"hours": str(hours), "include_test": "false"}
    if force:
        params["force"] = "true"
    url = base_url.rstrip("/") + "/analyze"
    try:
        timeout = aiohttp.ClientTimeout(total=ANALYZE_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(url, params=params) as resp:
                body = await resp.text()
                if resp.status != 200:
                    raise WaMonitorError(f"HTTP {resp.status}: {body[:300]}")
                data = json.loads(body)
    except WaMonitorError:
        raise
    except Exception as err:  # noqa: BLE001 — сеть, таймаут, не-JSON
        raise WaMonitorError(f"{type(err).__name__}: {err}") from err
    if not isinstance(data, dict) or "report" not in data:
        raise WaMonitorError(f"в ответе нет поля report: {str(data)[:300]}")
    return data


async def health(base_url: str) -> dict:
    url = base_url.rstrip("/") + "/health"
    try:
        timeout = aiohttp.ClientTimeout(total=HEALTH_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url) as resp:
                if resp.status != 200:
                    raise WaMonitorError(f"HTTP {resp.status}")
                return await resp.json(content_type=None)
    except WaMonitorError:
        raise
    except Exception as err:  # noqa: BLE001
        raise WaMonitorError(f"{type(err).__name__}: {err}") from err


def session_ok(h: dict) -> bool:
    """Все сессии WAHA в статусе WORKING (и хотя бы одна есть)."""
    sessions = h.get("session_status") or []
    return bool(sessions) and all(str(x.get("status", "")).upper() == "WORKING" for x in sessions)


def hours_since(last: dt.datetime | None, now: dt.datetime) -> int:
    """Часы с прошлого отчёта: вверх, в пределах 1…336; впервые — 72."""
    if last is None:
        return DEFAULT_HOURS
    h = math.ceil((now - last).total_seconds() / 3600)
    return max(MIN_HOURS, min(MAX_HOURS, h))


# --- оформление отчёта ------------------------------------------------------------

def render_report(raw: str) -> str:
    """Отчёт → безопасный HTML для Telegram.

    Всё экранируется (цитаты клиентов с <, >, & ничего не сломают), затем
    **жирный** / заголовки «#» → жирный, списки «-», «*» → «•».
    """
    from app.claude_answer import render_markdown

    return render_markdown(raw or "")


def split_lines(text: str, limit: int = TG_CHUNK) -> list[str]:
    """Режет по границам строк; слишком длинную строку — по словам/символам."""
    parts, chunk = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if chunk:
                parts.append(chunk.rstrip("\n"))
                chunk = ""
            parts.append(line[:cut])
            line = line[cut:].lstrip()
        if len(chunk) + len(line) + 1 > limit:
            parts.append(chunk.rstrip("\n"))
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        parts.append(chunk.rstrip("\n"))
    return [p for p in parts if p.strip()]


def strip_html(s: str) -> str:
    """Запасной вариант: если Telegram не принял разметку — тот же текст без тегов."""
    return html.unescape(re.sub(r"</?(b|i|code|a)( [^>]*)?>", "", s))


# --- хранилище: время последнего успешного отчёта каждого пользователя ---------------

STORE_FILE = pathlib.Path("data") / "wa_monitor.json"


class WaStore:
    def __init__(self, path: pathlib.Path = STORE_FILE) -> None:
        self.path = path
        self._data: dict = {"last_report": {}}
        if path.exists():
            try:
                self._data.update(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                logging.warning("Не удалось прочитать %s — начинаю заново.", path)

    def last(self, user_id: int) -> dt.datetime | None:
        v = self._data["last_report"].get(str(user_id))
        try:
            return dt.datetime.fromisoformat(v) if v else None
        except ValueError:
            return None

    def set_last(self, user_id: int, when: dt.datetime | None = None) -> None:
        self._data["last_report"][str(user_id)] = (when or now_dubai()).isoformat(timespec="seconds")
        try:
            self.path.parent.mkdir(exist_ok=True)
            self.path.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            logging.exception("Не удалось сохранить %s", self.path)
