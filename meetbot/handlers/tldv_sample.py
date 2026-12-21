"""/tldv_sample (только админ): по одному ответу каждого эндпоинта tl;dv без личных данных.

Бот присылает три JSON-файла. Николай пересылает их в чат с Claude — по ним пишется разбор
ответов tl;dv (ТЗ, раздел 4: структуру брать только из реальных ответов).
"""
from __future__ import annotations

import html
import json
import logging

from aiogram.types import BufferedInputFile, Message

from meetbot.config import MeetConfig
from meetbot.retry import ApiError
from meetbot.sample import Sanitizer
from meetbot.tldv import TldvClient

log = logging.getLogger(__name__)


def meeting_list(data) -> list:
    """Список встреч из ответа /meetings, как бы он ни был завёрнут."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "data", "meetings", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _shape(data) -> str:
    if isinstance(data, dict):
        return "ключи: " + ", ".join(list(data)[:15])
    if isinstance(data, list):
        return f"список из {len(data)}"
    return type(data).__name__


async def cmd_tldv_sample(message: Message, config: MeetConfig) -> None:
    try:
        await _sample(message, config)
    except Exception as err:  # noqa: BLE001
        log.exception("/tldv_sample")
        await message.answer("❌ " + html.escape(f"{type(err).__name__}: {err}"[:400]))


async def _sample(message: Message, config: MeetConfig) -> None:
    if not config.tldv_api_key:
        await message.answer("Не задан TLDV_API_KEY в meetbot/.env.")
        return
    await message.answer("🔎 Запрашиваю tl;dv…")
    clean = Sanitizer()
    files: list[tuple[str, object]] = []
    lines = ["🧪 <b>Образцы tl;dv</b> (личные данные заменены)"]
    async with TldvClient(config.tldv_api_key, config.tldv_base_url) as api:
        try:
            meetings = await api.meetings()
        except ApiError as err:
            log.warning("/tldv_sample: %s", err)
            await message.answer("❌ " + html.escape(str(err)[:400]))
            return
        files.append(("tldv_meetings.json", meetings))
        items = meeting_list(meetings)
        lines.append(f"• /meetings: {html.escape(_shape(meetings))}; встреч на странице: {len(items)}")
        first = next((m for m in items if isinstance(m, dict) and m.get("id")), None)
        if first is None:
            lines.append("Встреч нет (или не нашёл поле id) — транскрипт и notes не запрашивал.")
        else:
            mid = str(first["id"])
            for name, call in (("transcript", api.transcript), ("notes", api.notes)):
                try:
                    data = await call(mid)
                    files.append((f"tldv_{name}.json", data))
                    lines.append(f"• /{name}: {html.escape(_shape(data))}")
                except ApiError as err:
                    lines.append(f"• /{name}: ❌ {html.escape(str(err)[:200])}")
    for filename, data in files:
        body = json.dumps(clean(data), ensure_ascii=False, indent=2).encode("utf-8")
        await message.answer_document(BufferedInputFile(body, filename=filename))
    lines.append("\nПерешлите эти файлы в чат с Claude.")
    await message.answer("\n".join(lines))
