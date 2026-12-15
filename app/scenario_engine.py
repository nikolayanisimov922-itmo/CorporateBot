"""«🎬 Сценарий ролика»: шаги с Claude (промпты — content_kb/prompts/01…07).

Модель — SCENARIO_MODEL (по умолчанию claude-opus-5-5). Основная база знаний
(brand, rules, facts, style, performance, competitors) идёт первым блоком system
с кэшированием: генерация, проверка и правки читают её дешевле.
"""
from __future__ import annotations

import base64
import json
import logging
import re

from app import scenario_kb as kb

SEP = "====="


def _json(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("Claude не вернул JSON")
    return json.loads(m.group(0))


def _text(resp) -> str:
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()


def _system(step_prompt: str) -> list[dict]:
    return [
        {"type": "text", "text": "БАЗА ЗНАНИЙ IO DESIGN\n\n" + kb.core_context(),
         "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": step_prompt},
    ]


class Engine:
    def __init__(self, answerer, model: str, web_search_tool: str = "web_search_20250305") -> None:
        self.ai = answerer
        self.model = model
        self.web_search_tool = web_search_tool

    async def _ask(self, system, content, max_tokens: int, effort: str, tools=None) -> str:
        messages = [{"role": "user", "content": content}]
        kwargs = dict(model=self.model, max_tokens=max_tokens, system=system, messages=messages,
                      output_config={"effort": effort})
        if tools:
            kwargs["tools"] = tools
        out = []
        for _ in range(4):  # веб-поиск может прерываться (pause_turn) — продолжаем
            resp = await self.ai._create(**kwargs)
            out.append(_text(resp))
            if getattr(resp, "stop_reason", "") != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": resp.content}]
            kwargs["messages"] = messages
        return "\n".join(t for t in out if t).strip()

    # 1. Разбор запроса
    async def parse(self, text: str, previous: dict | None = None) -> dict:
        content = text if not previous else (
            "Уже разобранный запрос (JSON):\n" + json.dumps(previous, ensure_ascii=False)
            + "\n\nЧеловек дополнил:\n" + text
            + "\n\nВерни обновлённый JSON целиком: добавь новое, исправь то, что человек поменял, "
              "остальное оставь как было.")
        return _json(await self._ask([{"type": "text", "text": kb.prompt("01_parse_request.md")}],
                                     content, 3000, "low"))

    # 2. Паспорт проекта (с картинками)
    async def passport(self, materials) -> str:
        blocks: list[dict] = [{"type": "text", "text": f"Проект {materials.number}: {materials.root['name']}\n\n"
                               "Список файлов со ссылками:\n" + "\n".join(materials.files[:400])}]
        flags = materials.flags
        blocks.append({"type": "text", "text": (
            f"Служебно: файл Termination в договоре — {'ЕСТЬ (договор расторгнут)' if flags.get('termination') else 'нет'}; "
            f"рендеров — {flags.get('renders', 0)}; фото до — {flags.get('photos_before', 0)}; "
            f"файлов комплектации — {flags.get('equipment', 0)}; файлов стройки — {flags.get('construction', 0)}.")})
        for title, text in materials.texts:
            blocks.append({"type": "text", "text": f"===== {title} =====\n{text}"})
        for label, path in materials.images:
            try:
                data = base64.standard_b64encode(path.read_bytes()).decode()
            except OSError:
                continue
            blocks.append({"type": "text", "text": f"Изображение: {label}"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
        return await self._ask([{"type": "text", "text": kb.prompt("02_passport.md")}], blocks, 16000, "medium")

    # 3. Уточнение + предложенные акценты
    async def clarify(self, request: dict, passport: str | None, round_no: int = 1) -> dict:
        rule = ("Раунд 1: единственное уточнение за разговор — вопросы только о важном пропущенном, не больше 2–3."
                if round_no <= 1 else
                "Раунд 2+: вопросов НЕ задавай совсем, акценты не перечисляй. Одной-двумя строками подтверди, "
                "что учёл дополнение, и закончи «Нажмите «Создать сценарии».»")
        content = (f"РАУНД УТОЧНЕНИЯ: {round_no}. " + rule
                   + "\n\nРазобранный запрос:\n" + json.dumps(request, ensure_ascii=False)
                   + "\n\nПаспорт проекта:\n" + (passport or "проект не указан"))
        try:
            return _json(await self._ask([{"type": "text", "text": kb.prompt("03_clarify.md")}], content, 4000, "low"))
        except (ValueError, json.JSONDecodeError):
            logging.exception("Сценарии: уточнение без JSON")
            return {"message": "Что добавить или изменить? Ответьте текстом или голосом и нажмите «Создать сценарии».",
                    "suggested_accents": []}

    # 7. Тренды (только при виральной подаче)
    async def trends(self, request: dict, passport: str | None) -> str:
        content = ("Запрос:\n" + json.dumps(request, ensure_ascii=False)
                   + ("\n\nКоротко о проекте:\n" + passport[:4000] if passport else "")
                   + "\n\n===== references.md =====\n" + kb.read("references.md"))
        tools = [{"type": self.web_search_tool, "name": "web_search", "max_uses": 6}]
        return await self._ask([{"type": "text", "text": kb.prompt("07_trends.md")}], content, 12000, "medium", tools)

    def _context(self, request: dict, passport: str | None, trends: str | None) -> str:
        hooks = kb.used_hooks(request.get("project_number"))
        parts = [
            "===== ЗАПРОС МАРКЕТОЛОГА (JSON) =====\n" + json.dumps(request, ensure_ascii=False, indent=1),
            "===== ПАСПОРТ ПРОЕКТА =====\n" + (passport or "Проект не указан. Подбери подходящий кейс из "
                                                          "разобранных проектов ниже или пиши по экспертизе.\n\n"
                                                          + kb.other_passports()),
            "===== ОБРАЗЦЫ СЦЕНАРИЕВ ИЗ ЧАТА ПРОДАКШН =====\n" + kb.examples_block(request),
        ]
        if trends:
            parts.append("===== ТРЕНДЫ И РЕФЕРЕНСЫ (подача viral) =====\n" + trends)
        if hooks:
            parts.append("===== ХУКИ, КОТОРЫЕ УЖЕ БЫЛИ ПО ЭТОМУ ПРОЕКТУ — НЕ ПОВТОРЯТЬ =====\n" + "\n".join(hooks))
        return "\n\n".join(parts)

    # 4. Генерация трёх вариантов
    async def generate(self, request: dict, passport: str | None, trends: str | None,
                       fix: str | None = None, previous: str | None = None) -> str:
        content = self._context(request, passport, trends)
        if fix and previous:
            content += ("\n\n===== ПРЕДЫДУЩАЯ ВЕРСИЯ =====\n" + previous
                        + "\n\n===== ЗАМЕЧАНИЯ РЕДАКТОРА — ИСПРАВЬ =====\n" + fix
                        + "\n\nВерни все три варианта целиком в том же формате. Варианты без замечаний не меняй.")
        return await self._ask(_system(kb.prompt("04_generate.md")), content, 20000, "high")

    # 5. Проверка
    async def check(self, variants: str, request: dict, passport: str | None) -> dict:
        content = ("===== ПАСПОРТ ПРОЕКТА =====\n" + (passport or "проект не указан")
                   + "\n\n===== ЗАПРОС =====\n" + json.dumps(request, ensure_ascii=False)
                   + "\n\n===== ШАБЛОН ОТВЕТА (04_generate.md) =====\n" + kb.prompt("04_generate.md")
                   + "\n\n===== ВАРИАНТЫ НА ПРОВЕРКУ =====\n" + variants)
        try:
            return _json(await self._ask(_system(kb.prompt("05_check.md")), content, 8000, "medium"))
        except (ValueError, json.JSONDecodeError):
            logging.exception("Сценарии: проверка без JSON — считаем, что ок")
            return {"ok": True, "problems": []}

    async def write(self, request: dict, passport: str | None, trends: str | None, status=None) -> tuple[list[str], bool]:
        """Генерация + проверка, до двух кругов переписывания. (варианты, прошло ли проверку)."""
        text = await self.generate(request, passport, trends)
        ok = False
        for round_ in range(3):
            if status:
                await status("🧐 Проверяю сценарии по правилам и фактам…")
            res = await self.check(text, request, passport)
            ok = bool(res.get("ok"))
            if ok or round_ == 2:
                break
            fix = "\n".join(f"Вариант {p.get('variant')}: {p.get('problem')} → {p.get('fix')}"
                            for p in res.get("problems") or [])
            if status:
                await status("✍️ Исправляю замечания…")
            text = await self.generate(request, passport, trends, fix=fix, previous=text)
        return split_variants(text), ok

    # 6. Правки
    async def edit(self, current: str, instruction: str, request: dict, passport: str | None,
                   trends: str | None = None) -> str:
        content = ("===== ПАСПОРТ ПРОЕКТА =====\n" + (passport or "проект не указан")
                   + "\n\n===== ЗАПРОС =====\n" + json.dumps(request, ensure_ascii=False)
                   + ("\n\n===== ТРЕНДЫ =====\n" + trends if trends else "")
                   + "\n\n===== ШАБЛОН ФОРМАТА (04_generate.md) =====\n" + kb.prompt("04_generate.md")
                   + "\n\n===== ТЕКУЩАЯ ВЕРСИЯ =====\n" + current
                   + "\n\n===== ПРАВКИ ЧЕЛОВЕКА =====\n" + instruction)
        return await self._ask(_system(kb.prompt("06_edit.md")), content, 16000, "medium")

    async def redo(self, n: int, variants: list[str], request: dict, passport: str | None,
                   trends: str | None) -> str:
        """Переписать вариант N заново в ДРУГОМ формате (не как остальные)."""
        others = "\n\n".join(v for i, v in enumerate(variants, 1) if i != n)
        content = (self._context(request, passport, trends)
                   + "\n\n===== ДРУГИЕ ВАРИАНТЫ (их формат и хук не повторять) =====\n" + others
                   + f"\n\n===== СТАРЫЙ ВАРИАНТ {n} (переписать полностью, в другом формате и с другим хуком) =====\n"
                   + variants[n - 1]
                   + f"\n\nВерни ТОЛЬКО новый вариант {n} в формате шаблона, начиная со строки «Вариант {n} · …».")
        return await self._ask(_system(kb.prompt("04_generate.md")), content, 12000, "high")


def split_variants(text: str) -> list[str]:
    parts = [p.strip() for p in (text or "").split(SEP) if p.strip()]
    return parts


def renumber(variant: str, n: int) -> str:
    return re.sub(r"^\s*Вариант\s+\d+", f"Вариант {n}", variant, count=1)
