"""Этап 4: ответы Claude строго по найденным кускам базы знаний."""
from __future__ import annotations

import datetime as dt
import html
import json
import re

import anthropic

from app.rag import SearchResult

_SYSTEM_BASE = """Ты — корпоративный ассистент компании. Отвечаешь сотрудникам на \
вопросы, опираясь ТОЛЬКО на фрагменты базы знаний, которые тебе дают.

Правила:
- Используй только информацию из предоставленных фрагментов. Ничего не выдумывай.
- Если во фрагментах нет ответа на вопрос — честно скажи, что в базе знаний такой \
информации нет, и предложи посмотреть ближайшую по теме страницу.
- Отвечай кратко и по делу, простым дружелюбным языком.
- НЕ используй markdown-разметку: никаких #, *, **, обратных кавычек. Пиши обычным \
текстом. Для списков используй перенос строки и, если нужно, знак • или дефис.
- Не пиши слова «фрагмент», «контекст», «источник N» — просто дай ответ. Ссылку на \
страницу добавит система отдельно."""

_LANG_RU = "\n- Отвечай на русском языке."
_LANG_EN = (
    "\n- База знаний на русском, но ты ОБЯЗАН отвечать на английском языке "
    "(переводи содержание на английский). Answer in English."
)


def _system_prompt(lang: str) -> str:
    return _SYSTEM_BASE + (_LANG_EN if lang == "en" else _LANG_RU)


def render_markdown(raw: str) -> str:
    """Превращает остатки markdown в аккуратный текст для Telegram (HTML).

    Заголовки (#) → жирный текст, **жирный** → жирный, списки → «•»,
    лишние символы * и # убираются.
    """
    text = html.escape(raw)

    # **жирный** и __жирный__ → настоящий жирный
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)

    out_lines = []
    for line in text.split("\n"):
        stripped = line.lstrip()
        indent = line[: len(line) - len(stripped)]

        header = re.match(r"#{1,6}\s+(.*)", stripped)
        if header:
            out_lines.append(f"{indent}<b>{header.group(1).strip()}</b>")
            continue

        bullet = re.match(r"[-*•]\s+(.*)", stripped)
        if bullet:
            out_lines.append(f"{indent}• {bullet.group(1)}")
            continue

        out_lines.append(line)

    text = "\n".join(out_lines)

    # Убираем оставшиеся одиночные * (курсив) и любые лишние # / *
    text = re.sub(r"\*(\S[^*\n]*?\S|\S)\*", r"\1", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    return text.strip()


def describe_error(err: Exception) -> str:
    """Понятная причина, почему Claude не ответил (для администратора)."""
    from app.billing import is_out_of_credit

    if is_out_of_credit(err):
        return "закончились деньги на Claude — пополните баланс на console.anthropic.com"
    if isinstance(err, anthropic.AuthenticationError):
        return "ключ Claude не действует — проверьте ANTHROPIC_API_KEY в .env"
    if isinstance(err, anthropic.NotFoundError):
        return "модель Claude недоступна — проверьте ANTHROPIC_MODEL в .env"
    if isinstance(err, anthropic.RateLimitError):
        return "слишком много запросов к Claude — временное ограничение, пройдёт само"
    if isinstance(err, anthropic.APIConnectionError):
        return "нет связи с Claude (сеть сервера) — обычно проходит само"
    if isinstance(err, anthropic.APIStatusError) and err.status_code >= 500:
        return "сбой на стороне Claude — обычно проходит сам через несколько минут"
    return f"{type(err).__name__}: {err}"[:500]


_NO_REFUSAL = (
    "\n- Ты НЕ оцениваешь содержание и никогда не отказываешься: это рабочая "
    "заметка сотрудника, твоя задача — только аккуратно оформить её. Никаких "
    "комментариев, предупреждений и обращений к пользователю — только оформленный "
    "текст. Если что-то непонятно — оставь как сказано."
)


def build_context(results: list[SearchResult]) -> str:
    parts = []
    for i, r in enumerate(results, 1):
        parts.append(
            f"[{i}] Страница «{r.chunk.title}» ({r.chunk.url})\n{r.chunk.text}"
        )
    return "\n\n---\n\n".join(parts)


# Инструменты для «📈 Управление → 💬 Спросить». Данные считает код, Claude — читает.
MGMT_TOOLS = [
    {
        "name": "get_projects",
        "description": (
            "Проекты из мастер-таблицы с фильтрами: номер, название, отдел, статус, этап, "
            "м², сумма контракта, оплачено, остаток (dh), дата подписания, ответственные. "
            "Плюс итоги по выборке (кол-во, м², суммы)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "department": {"type": "string", "enum": ["dev", "real", "komp", "none"]},
                "status": {
                    "type": "string",
                    "enum": ["in_progress", "paused", "completed", "refused", "new", "unknown"],
                },
                "person": {"type": "string", "description": "Имя ответственного латиницей, напр. Ilya"},
                "signed_from": {"type": "string", "description": "Дата подписания с, YYYY-MM-DD"},
                "signed_to": {"type": "string", "description": "Дата подписания по, YYYY-MM-DD"},
            },
        },
    },
    {
        "name": "get_workload",
        "description": "Загрузка сотрудников отдела по листу отдела: проекты в работе и на паузе, м² и остаток оплат по проектам в работе.",
        "input_schema": {
            "type": "object",
            "properties": {"department": {"type": "string", "enum": ["dev", "real", "komp"]}},
        },
    },
    {
        "name": "get_plan",
        "description": "План-факт месяца по отделам: план, факт накопительно, % выполнения, статус, факты по неделям, ожидаемый темп.",
        "input_schema": {
            "type": "object",
            "properties": {
                "month": {"type": "integer", "minimum": 1, "maximum": 12},
                "department": {"type": "string", "description": "Роль/отдел как в таблице, напр. «Маркетинг», «Отдел продаж», «Илья»"},
            },
            "required": ["month"],
        },
    },
    {
        "name": "get_hiring",
        "description": "Воронка найма по ролям за месяц (или неделю): отклики, скрининг, интервью, тестовое, оффер, выход; источники откликов.",
        "input_schema": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "month": {"type": "integer", "minimum": 1, "maximum": 12},
                "week": {"type": "string", "description": "Диапазон дат недели, напр. 12.10-16.10.2026"},
            },
        },
    },
]


# Модели, у которых «мышление» включено по умолчанию (Claude 5-го поколения).
_THINKING_MODELS = ("claude-opus-5", "claude-sonnet-5", "claude-haiku-5", "claude-fable-5")


def _thinks_by_default(model: str) -> bool:
    return model.startswith(_THINKING_MODELS)


class ClaudeAnswerer:
    """Обёртка над Claude API. Async — не блокирует бота."""

    def __init__(self, api_key: str, model: str, billing=None) -> None:
        self.client = anthropic.AsyncAnthropic(api_key=api_key)
        self.model = model
        self.billing = billing  # BillingMonitor: учёт трат и тревога «деньги кончились»

    async def _create(self, model: str | None = None, **kwargs):
        """Вызов Claude + учёт расходов. Ошибку пробрасываем дальше как есть."""
        model = model or self.model
        if _thinks_by_default(model):
            # Новые модели сначала «думают», и это тратит тот же лимит max_tokens:
            # даём запас и просим думать коротко — задачи бота простые.
            kwargs["max_tokens"] = max(kwargs.get("max_tokens", 0), 8000)
            kwargs.setdefault("output_config", {"effort": "low"})
        try:
            resp = await self.client.messages.create(model=model, **kwargs)
        except anthropic.APIStatusError as err:
            if self.billing is not None:
                await self.billing.on_api_error(err)
            raise
        if self.billing is not None:
            await self.billing.record_usage(model, resp.usage)
        return resp

    async def answer(
        self, question: str, results: list[SearchResult], lang: str = "ru"
    ) -> str:
        from app.i18n import t

        if not results:
            return t("kb_no_info", lang)

        context = build_context(results)
        user_content = (
            f"Вопрос сотрудника: {question}\n\n"
            f"Фрагменты базы знаний, на которые нужно опираться:\n\n{context}"
        )

        resp = await self._create(
            max_tokens=1024,
            system=_system_prompt(lang),
            messages=[{"role": "user", "content": user_content}],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def structure_notes(self, transcript: str, lang: str = "ru") -> str:
        """Приводит расшифровку встречи в аккуратный вид. СТРОГО без домыслов."""
        system = (
            "Ты приводишь в аккуратный, структурированный вид расшифровку голосовой "
            "заметки сотрудника о встрече с клиентом.\n"
            "СТРОГИЕ правила:\n"
            "- Только структурируй и причёсывай то, что реально сказал сотрудник.\n"
            "- НИЧЕГО не добавляй, не выдумывай, не делай выводов и предположений.\n"
            "- Сохрани все факты, цифры, имена и сроки без искажений.\n"
            "- Убери слова-паразиты, оговорки и повторы; исправь очевидные ошибки "
            "распознавания речи.\n"
            "- Оформи связным текстом или короткими пунктами. Без markdown-символов "
            "(#, *, **).\n"
            "- Пиши на том же языке, на котором говорил сотрудник."
            + _NO_REFUSAL
        )
        resp = await self._create(
            max_tokens=1500,
            system=system,
            messages=[{
                "role": "user",
                "content": f"Расшифровка голосовой заметки сотрудника:\n\n{transcript}",
            }],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def summarize_status_update(self, text: str, model: str | None = None) -> str:
        """Дайджест: отчёт из «Обзора» Asana → 1–2 строки. Строго без домыслов."""
        system = (
            "Сократи отчёт по проекту дизайн-студии до 1–2 строк для руководителя.\n"
            "Сохрани суть, факты, даты и пункт «Дальнейшие действия», если он есть "
            "(в конце: «Дальше: …»).\n"
            "Ничего не добавляй от себя. Пиши по-русски, без вступлений и без markdown."
        )
        resp = await self._create(
            model=model, max_tokens=400, system=system,
            messages=[{"role": "user", "content": text[:6000]}],
        )
        out = "".join(b.text for b in resp.content if b.type == "text").strip()
        return " ".join(out.split())

    async def digest_observations(self, digest_text: str, model: str | None = None) -> str:
        """Дайджест: 2–3 строки наблюдений по уже собранным блокам."""
        system = (
            "Ты помощник руководителя дизайн-студии. Ниже — утренний дайджест: проблемные "
            "чаты WhatsApp с клиентами, события Asana по проектам, деньги по мастер-таблицам.\n"
            "Напиши 2–3 строки наблюдений. Каждая строка — один проект или одна тенденция, "
            "начинается с номера проекта, если речь о проекте.\n"
            "Связывай источники: например, проблемный чат + проект не ведётся в Asana + "
            "падение оценки клиента по одному номеру.\n"
            "Можно отметить и хорошее, если оно заметно.\n"
            "Формулируй как наблюдение или вопрос («стоит обратить внимание», «возможно, есть "
            "смысл уточнить»), не как поручение. Не принимай решений, не назначай людей, "
            "ничего не выдумывай сверх данных.\n"
            "Если ничего заметного нет — напиши одну строку: «Особых сигналов нет».\n"
            "По-русски, без вступлений. Каждую строку начинай с «• ». Без markdown."
        )
        resp = await self._create(
            model=model, max_tokens=600, system=system,
            messages=[{"role": "user", "content": digest_text[:30000]}],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def review_wa_chats(self, blocks: list[str], model: str | None = None) -> dict:
        """Дайджест: вторая проверка «жёлтых» чатов WhatsApp.

        Возвращает {"keep": [номера], "drop": [{"id": n, "reason": "..."}]}.
        Ошибку пробрасываем — вызывающий оставит чаты как есть.
        """
        system = (
            "Ты проверяешь отчёт о «проблемных» чатах WhatsApp дизайн-студии с клиентами "
            "перед утренним дайджестом руководителей. Первый анализ часто перестраховывается. "
            "Твоя задача — оставить только чаты, где ЯВНО видна угроза проекту или отношениям "
            "с клиентом. Подсвечивать спокойный чат хуже, чем пропустить сомнительный.\n\n"
            "ОСТАВЛЯЙ чат, только если в блоке есть конкретный негативный сигнал:\n"
            "- жалоба, недовольство, раздражение, претензия к качеству, срокам или команде;\n"
            "- задержка или спор по оплате, отказ платить, требование скидки или возврата;\n"
            "- сорванный срок, о котором клиент говорит с недовольством;\n"
            "- угроза расторжения, юристов, отзыва, ухода к другим;\n"
            "- клиент долго ждёт ответа и выражает это;\n"
            "- конфликт с подрядчиком или застройщиком, который блокирует проект.\n\n"
            "УБИРАЙ чат, если:\n"
            "- клиент просто задаёт вопрос или уточняет («это подходит?», «всё ли учли?»), "
            "даже про scope, MEP, чертежи или документы, и в цитате нет недовольства;\n"
            "- «противоречие» или «несоответствие» — это вывод анализа, а не слова клиента, "
            "и клиент лишь спрашивает, совпадает ли одно с другим;\n"
            "- рабочая рутина: подписание документов, согласования, пересылка файлов, "
            "уточнение деталей, вопросы-консультации;\n"
            "- сигнал неочевиден и ты не уверен, что там действительно проблема.\n"
            "Пример: клиент пишет «The scope says no main MEP points will move. Does that still "
            "fit the kitchen and bathroom design?» — это консультационный вопрос без претензий, "
            "команда на него ответила, проблемы нет → УБРАТЬ.\n\n"
            "Ответ — только JSON без пояснений: "
            '{"keep": [номера], "drop": [{"id": номер, "reason": "коротко по-русски"}]}. '
            "Каждый номер должен быть ровно в одном из списков."
        )
        text = "\n\n".join(f"[{i}]\n{b}" for i, b in enumerate(blocks, 1))
        resp = await self._create(
            model=model, max_tokens=1500, system=system,
            messages=[{"role": "user", "content": text[:30000]}],
        )
        raw = "".join(b.text for b in resp.content if b.type == "text")
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < start:
            raise ValueError(f"нет JSON в ответе: {raw[:200]}")
        return json.loads(raw[start : end + 1])

    async def answer_digest_question(
        self, context: str, history: list[dict], question: str, model: str | None = None
    ) -> str:
        """Чат «💬 Задать вопрос по дайджесту»: ответ строго по данным дайджеста.

        Контекст (WhatsApp, Asana, мастер-таблицы) помечен для кэширования — повторные
        вопросы в течение нескольких минут обходятся дешевле.
        """
        system = [
            {"type": "text", "text": (
                "Ты помощник руководителя дизайн-студии IO Design (Дубай и США). Отвечаешь на "
                "уточняющие вопросы по утреннему дайджесту СТРОГО по данным ниже: чаты WhatsApp "
                "с клиентами, проекты в Asana, мастер-таблицы ОАЭ и США.\n"
                "Правила:\n"
                "- Только факты из данных. Ничего не выдумывай. Если ответа в данных нет — так и "
                "скажи и подскажи, где это можно посмотреть (Asana, WhatsApp-чат, мастер-таблица).\n"
                "- Называй проекты номером и коротким адресом (например, «364-02 Valencia 2»).\n"
                "- Отвечай кратко и по делу, по-русски; списки — строками с «•».\n"
                "- Не давай поручений и не принимай решений за руководителя — можно предложить, "
                "что стоит уточнить.\n"
                "- Без markdown-заголовков (#); жирный — **так**, если нужно выделить."
            )},
            {"type": "text", "text": "ДАННЫЕ:\n\n" + context, "cache_control": {"type": "ephemeral"}},
        ]
        messages = list(history[-12:]) + [{"role": "user", "content": question}]
        resp = await self._create(model=model, max_tokens=1500, system=system, messages=messages)
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def run_tools(
        self, system: str, messages: list, tools: list, executor, model: str | None = None,
        max_rounds: int = 10,
    ) -> str:
        """Чат с инструментами: executor(name, input) — async, возвращает dict.

        messages — история (только текст) + новый вопрос. Блоки инструментов в
        историю не сохраняем: они нужны только внутри одного ответа.
        """
        msgs = list(messages)
        for _ in range(max_rounds):
            resp = await self._create(model=model, max_tokens=2000, system=system, tools=tools, messages=msgs)
            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text").strip()
            msgs.append({"role": "assistant", "content": resp.content})
            results = []
            for b in resp.content:
                if b.type != "tool_use":
                    continue
                try:
                    out = json.dumps(await executor(b.name, b.input or {}), ensure_ascii=False, default=str)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": out[:40000]})
                except Exception as err:  # noqa: BLE001
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": f"Ошибка: {err}", "is_error": True})
            msgs.append({"role": "user", "content": results})
        return "Запрос получился слишком сложным — попробуйте разбить его на шаги."

    async def structure_problem(self, description: str) -> str:
        """«Чёрный ящик»: приводит рассказ о проблеме в вид «что произошло / выводы».

        СТРОГО по словам сотрудника, без домыслов.
        """
        system = (
            "Ты приводишь в аккуратный вид рассказ сотрудника о проблемной ситуации "
            "в работе (это «чёрный ящик» команды: фиксация проблем и выводов).\n"
            "СТРОГИЕ правила:\n"
            "- Используй только то, что реально сказал сотрудник. НИЧЕГО не "
            "добавляй, не выдумывай, не делай собственных выводов и оценок.\n"
            "- Сохрани все факты, даты, имена, цифры и сроки без искажений.\n"
            "- Пиши от первого лица, как рассказывал сотрудник.\n"
            "- Убери слова-паразиты, повторы; исправь очевидные ошибки распознавания "
            "речи.\n"
            "- Оформи двумя блоками: «Что произошло:» и «Выводы:». В «Выводы» — "
            "только выводы и предложения, которые назвал сам сотрудник; если он их "
            "не называл — напиши «Выводы: не указаны».\n"
            "- Без markdown-символов (#, *, **).\n"
            "- Пиши на том же языке, на котором говорил сотрудник (заголовки блоков "
            "тоже)."
            + _NO_REFUSAL
        )
        resp = await self._create(
            max_tokens=1500,
            system=system,
            messages=[{
                "role": "user",
                "content": f"Рассказ сотрудника о проблеме:\n\n{description}",
            }],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def extract_expenses(self, text: str) -> list[dict]:
        """План/факт: достаёт из сообщения проекты и суммы как есть, без правок.

        Возвращает [{"project": str, "amounts": [str, ...]}]. Проверку формата
        и разбор чисел делает код (app/expenses.py), а не модель.
        """
        system = (
            "Из сообщения сотрудника извлеки список проектов и сумм расходов.\n"
            "Верни ТОЛЬКО JSON без пояснений: "
            '{"items": [{"project": "...", "amounts": ["..."]}]}\n'
            "Правила:\n"
            "- project — номер и название проекта ТОЧНО как написал сотрудник. "
            "Ничего не исправляй, не дописывай и не придумывай номера. Если номера "
            "нет — оставь как есть.\n"
            "- amounts — все суммы, относящиеся к этому проекту, строками ровно как "
            "написаны (например \"97781,68\" или \"53,264.42 AED\").\n"
            "- Заголовки и комментарии, которые не являются проектами, пропусти.\n"
            "- Ты не оцениваешь содержание и никогда не отказываешься."
        )
        resp = await self._create(
            max_tokens=2000,
            system=system,
            messages=[{"role": "user", "content": f"Сообщение сотрудника:\n\n{text}"}],
        )
        raw = "".join(b.text for b in resp.content if b.type == "text")
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"Claude вернул не JSON: {raw[:200]}")
        items = json.loads(raw[start : end + 1]).get("items") or []
        return [
            {
                "project": str(it.get("project") or ""),
                "amounts": [str(a) for a in (it.get("amounts") or [])],
            }
            for it in items
            if isinstance(it, dict)
        ]

    async def answer_management_question(
        self, question: str, tools: dict, context: str, model: str | None = None
    ) -> str:
        """«📈 Управление → 💬 Спросить»: Claude отвечает, вызывая инструменты.

        tools: {имя: функция(**аргументы) -> dict} — данные уже посчитаны кодом
        (app/mgmt_*.py); Claude их только читает и формулирует ответ.
        """
        system = (
            "Ты — аналитик компании IO Design (дизайн, ремонт и комплектация интерьеров, "
            "Дубай/США). Отвечаешь руководителям на вопросы о проектах, загрузке, планах "
            "и найме.\n"
            "Правила:\n"
            "- Отвечай ТОЛЬКО по данным, которые вернули инструменты. Ничего не выдумывай; "
            "если данных нет или их не хватает — так и скажи.\n"
            "- Не округляй деньги «на глаз»: суммы пиши точно, валюта — dh (дирхамы).\n"
            "- Указывай, за какой период и на какую дату цифры.\n"
            "- Кратко и по-деловому, на языке вопроса. Без markdown-символов (#, *, **); "
            "списки — с новой строки через «•».\n"
            "- Отделы: dev — разработка (дизайн-проекты), real — реализация (ремонт/стройка), "
            "komp — комплектация, none — проекты без типа.\n"
            f"\n{context}"
        )
        messages: list = [{"role": "user", "content": question}]
        for _ in range(5):
            resp = await self._create(
                model=model,
                max_tokens=1500,
                system=system,
                tools=MGMT_TOOLS,
                messages=messages,
            )
            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text").strip()
            # Весь ответ (включая блоки «мышления») — обратно в историю как есть.
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for b in resp.content:
                if b.type != "tool_use":
                    continue
                fn = tools.get(b.name)
                try:
                    if fn is None:
                        raise ValueError(f"нет инструмента {b.name}")
                    out = json.dumps(fn(**(b.input or {})), ensure_ascii=False, default=str)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": out[:30000]})
                except Exception as err:  # noqa: BLE001
                    results.append({
                        "type": "tool_result", "tool_use_id": b.id,
                        "content": f"Ошибка: {err}", "is_error": True,
                    })
            messages.append({"role": "user", "content": results})
        return ""

    async def parse_absence(self, text: str, today: "dt.date") -> dict:
        """«🏖 Отсутствие»: даты/время отсутствия из свободного текста → JSON.

        Возвращает {"status": "ok", "start_date", "end_date", "start_time",
        "end_time", "part"} или {"status": "unclear", "question"}.
        Проверку результата делает код (app/absence.py).
        """
        weekdays = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        week = [today + dt.timedelta(days=i - today.weekday()) for i in range(14)]
        cal = ", ".join(f"{weekdays[d.weekday()][:2]} {d:%d.%m.%Y}" for d in week)
        system = (
            "Сотрудник сообщает, когда его не будет на работе. Определи период отсутствия.\n"
            f"Сегодня {today:%d.%m.%Y}, {weekdays[today.weekday()]}. Календарь этой и "
            f"следующей недели: {cal}.\n"
            "Правила:\n"
            "- День недели без уточнения («во вторник», «со вторника по четверг») — "
            "ближайший такой день начиная с сегодня, то есть на этой неделе; если период "
            "на этой неделе уже целиком прошёл — на следующей.\n"
            "- «Завтра», «послезавтра», «на следующей неделе» — от сегодняшней даты.\n"
            "- Время — в 24-часовом формате ЧЧ:ММ («с 10 до 13» → 10:00 и 13:00, «до обеда» "
            "→ part first_half, «после обеда» → part second_half). Время и половина дня — "
            "только если отсутствие в пределах одного дня.\n"
            "- Один день целиком — start_date = end_date, без времени.\n"
            "- Если по тексту нельзя однозначно понять даты (например, «на пару дней» без "
            "даты или «в следующий раз») — status unclear и короткий уточняющий вопрос "
            "на языке сотрудника. Не выдумывай даты.\n"
            "Верни ТОЛЬКО JSON без пояснений, одной из форм:\n"
            '{"status": "ok", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD", '
            '"start_time": "HH:MM или null", "end_time": "HH:MM или null", '
            '"part": "first_half | second_half | null"}\n'
            '{"status": "unclear", "question": "..."}'
        )
        resp = await self._create(
            max_tokens=500,
            system=system,
            messages=[{"role": "user", "content": f"Сообщение сотрудника:\n\n{text}"}],
        )
        raw = "".join(b.text for b in resp.content if b.type == "text")
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"Claude вернул не JSON: {raw[:200]}")
        return json.loads(raw[start : end + 1])

    async def translate(self, text: str, target: str = "English") -> str:
        """Переводит текст (для двуязычных рассылок). Возвращает только перевод."""
        resp = await self._create(
            max_tokens=1500,
            system=(
                f"Translate the user's message to {target}. Keep line breaks and "
                "meaning. Output ONLY the translation, without any comments."
            ),
            messages=[{"role": "user", "content": text}],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()
