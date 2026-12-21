"""Все обращения бота встреч к Claude (ТЗ, разделы 7, 8, 10).

Через ClaudeAnswerer._create корпоративного бота: те же настройки моделей 5-го
поколения (max_tokens ≥ 8000, effort) и учёт расходов (MeetBilling).
Модели: SMART (Sonnet) — договорённости и ответы; FAST (Haiku) — разбор запросов,
выбор встреч, запасное summary.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from meetbot.textutil import WEEKDAYS, extract_json

SMART = "claude-sonnet-5-5"
FAST = "claude-haiku-5-5"
MAX_TRANSCRIPT = 150_000      # символов на одну встречу при извлечении договорённостей
MAX_QA_TRANSCRIPT = 40_000    # символов на встречу в ответе на вопрос (до 5 встреч)

log = logging.getLogger(__name__)


def _text(resp) -> str:
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()


def _lang_rule(lang: str) -> str:
    return "Отвечай по-английски." if lang == "en" else "Отвечай по-русски."


class MeetAI:
    def __init__(self, answerer, smart: str = SMART, fast: str = FAST) -> None:
        self.a = answerer  # app.claude_answer.ClaudeAnswerer
        self.smart = smart
        self.fast = fast

    async def _ask(self, model: str, system: str, user: str, max_tokens: int = 2000,
                   effort: str | None = None) -> str:
        kw = {}
        if effort:
            kw["output_config"] = {"effort": effort}
        resp = await self.a._create(model=model, max_tokens=max_tokens, system=system,
                                    messages=[{"role": "user", "content": user}], **kw)
        return _text(resp)

    # --- после встречи ---------------------------------------------------------------------
    async def summarize(self, title: str, transcript: str) -> str:
        system = ("Ты делаешь краткое содержание рабочей встречи по транскрипту. По-русски, "
                  "5–12 пунктов: о чём говорили, что решили, кто что делает. Только то, что есть "
                  "в транскрипте, ничего не додумывай. Без вступлений и без разметки Markdown, "
                  "пункты начинай с «• ».")
        return await self._ask(self.fast, system, f"Встреча: {title}\n\nТранскрипт:\n{transcript[:MAX_TRANSCRIPT]}",
                               max_tokens=1500)

    async def extract_agreements(self, title: str, start: dt.datetime | None, participants: list[str],
                                 people: list[str], transcript: str) -> list[dict]:
        day = f"{start:%Y-%m-%d} ({WEEKDAYS[start.weekday()]})" if start else "неизвестна"
        system = (
            "Ты выделяешь договорённости из транскрипта рабочей встречи компании (дизайн интерьеров, "
            "ремонт, комплектация). Договорённость — конкретное поручение или обещание сделать: "
            "кто, что, к какому сроку. Не выдумывай: только то, что реально прозвучало.\n"
            "Верни СТРОГО JSON-массив без пояснений. Элемент:\n"
            '{"text": "короткая формулировка задачи в повелительном наклонении, по-русски", '
            '"assignee": "как назвали исполнителя (имя) или пустая строка", '
            '"due": "YYYY-MM-DD или пустая строка", "due_raw": "как прозвучал срок или пустая строка", '
            '"project_number": "номер объекта вида 379-02, 379 или US112, если прозвучал, иначе пустая строка", '
            '"important": true|false}\n'
            "important = true для крупных задач, ключевых клиентов, решений, которые надо держать в фокусе; "
            "мелкие бытовые поручения — false.\n"
            f"Дата встречи: {day}. Относительные сроки («до пятницы», «завтра») переводи в дату от неё.\n"
            "Если договорённостей нет — верни []."
        )
        user = (f"Встреча: {title}\nУчастники: {', '.join(participants) or 'неизвестно'}\n"
                f"Сотрудники компании (для имён исполнителей): {', '.join(people)}\n\n"
                f"Транскрипт:\n{transcript[:MAX_TRANSCRIPT]}")
        raw = await self._ask(self.smart, system, user, max_tokens=12000, effort="medium")
        data = extract_json(raw)
        if not isinstance(data, list):
            raise ValueError("договорённости: ожидался массив")
        return [d for d in data if isinstance(d, dict) and str(d.get("text", "")).strip()]

    # --- разбор запросов -------------------------------------------------------------------
    async def classify(self, text: str, history: list[tuple[str, str]], one_meeting: bool = False) -> dict:
        system = (
            "Ты разбираешь сообщение руководителя боту его встреч. Верни СТРОГО JSON: "
            '{"intent": "question|tasks|check|recent"}.\n'
            "tasks — просит поставить задачи в Asana по встрече (\"поставь задачи…\", \"поставь Аяне…\").\n"
            "check — спрашивает, что с договорённостями / выполнены ли задачи по встрече.\n"
            "recent — просит список последних встреч.\n"
            "question — любой другой вопрос о содержании встреч (в том числе уточняющий)."
        )
        hist = "\n".join(f"{r}: {t}" for r, t in history[-6:])
        raw = await self._ask(self.fast, system, f"Предыдущие сообщения:\n{hist or '—'}\n\nСообщение: {text}",
                              max_tokens=300)
        try:
            data = extract_json(raw)
        except ValueError:
            return {"intent": "question"}
        if data.get("intent") not in ("question", "tasks", "check", "recent"):
            data["intent"] = "question"
        return data

    async def pick_meetings(self, request: str, candidates: list[dict], limit: int,
                            history: list[tuple[str, str]] | None = None) -> dict:
        """Выбор встреч под запрос. candidates: [{id, title, date, summary}].

        Возвращает {"ids": [...], "person": "…", "unclear": bool}. Для задач/проверки
        limit=1: если подходит несколько, ids содержит всех кандидатов и unclear=true.
        """
        system = (
            "Ты выбираешь встречи, к которым относится запрос руководителя. Используй только список "
            "ниже (название, дата, краткое содержание). Верни СТРОГО JSON: "
            '{"ids": ["id", …], "person": "имя человека из запроса или пустая строка", "unclear": true|false}.\n'
            f"Выбери не больше {limit} самых подходящих. "
            + ("Если однозначно определить одну встречу нельзя, верни до 5 подходящих и unclear=true. "
               "«Последняя встреча» — самая свежая по дате. " if limit == 1 else
               "Если подходящих нет — ids пустой. ")
            + "Не придумывай id."
        )
        lines = [f"- id={c['id']} | {c['date']} | {c['title']} | {c['summary'][:400]}" for c in candidates]
        hist = "\n".join(f"{r}: {t}" for r, t in (history or [])[-6:])
        raw = await self._ask(self.fast, system,
                              f"Предыдущие сообщения:\n{hist or '—'}\n\nЗапрос: {request}\n\nВстречи:\n" + "\n".join(lines),
                              max_tokens=600)
        try:
            data = extract_json(raw)
        except ValueError:
            return {"ids": [], "person": "", "unclear": True}
        known = {c["id"] for c in candidates}
        ids = [str(i) for i in data.get("ids") or [] if str(i) in known]
        return {"ids": ids, "person": str(data.get("person") or ""), "unclear": bool(data.get("unclear"))}

    async def answer(self, question: str, meetings: list[dict], history: list[tuple[str, str]],
                     lang: str) -> str:
        """meetings: [{title, date, summary, transcript}] — только доступные пользователю."""
        system = (
            "Ты помощник руководителя и отвечаешь на вопросы по его рабочим встречам. Опирайся ТОЛЬКО "
            "на транскрипты ниже. В ответе обязательно называй встречу и дату («На планёрке продаж "
            "15.12 решили…»). Если ответа во встречах нет, так и скажи: «во встречах за 3 недели "
            "этого не обсуждали» (по-английски — аналогично). Ничего не придумывай. Кратко, по делу, "
            f"без разметки Markdown. {_lang_rule(lang)}"
        )
        blocks = [f"=== {m['title']} — {m['date']} ===\nКраткое содержание: {m['summary'][:2000]}\n"
                  f"Транскрипт:\n{m['transcript'][:MAX_QA_TRANSCRIPT]}" for m in meetings]
        hist = "\n".join(f"{r}: {t}" for r, t in history[-6:])
        user = f"Встречи:\n\n" + "\n\n".join(blocks) + f"\n\nПредыдущие сообщения:\n{hist or '—'}\n\nВопрос: {question}"
        return await self._ask(self.smart, system, user, max_tokens=4000)

    async def parse_edit(self, text: str, current: dict, today: dt.date) -> dict:
        """Правка задачи обычным текстом → изменённые поля."""
        system = (
            "Руководитель правит задачу перед постановкой в Asana. Верни СТРОГО JSON только с теми "
            'полями, которые он меняет: {"text": "…", "assignee": "имя", "due": "YYYY-MM-DD", '
            '"project_number": "379-02"}. Пустой объект, если ничего не понятно.\n'
            f"Сегодня {today:%Y-%m-%d} ({WEEKDAYS[today.weekday()]}); относительные сроки переводи в дату."
        )
        raw = await self._ask(self.fast, system,
                              f"Текущая задача: {json.dumps(current, ensure_ascii=False)}\n\nПравка: {text}",
                              max_tokens=500)
        try:
            data = extract_json(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
