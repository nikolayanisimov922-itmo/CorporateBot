"""Утренний дайджест → блок «Чаты WhatsApp».

Отчёт делает сервис wa-collector (POST /analyze). Здесь — разбор по рынкам:
блоки отчёта разделены пустой строкой; блок чата начинается с 🔴 или 🟡;
США — если название начинается с «US» или номер из списка старых американских.
Шапку сервиса не используем — у каждого получателя своя.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from app.digest_common import OLD_US
from app.wa_monitor import render_report

RED, YELLOW = "🔴", "🟡"


@dataclass
class Chat:
    color: str  # 🔴 / 🟡
    us: bool
    raw: str


def parse(report: str) -> list[Chat]:
    chats = []
    for block in re.split(r"\n\s*\n", (report or "").strip()):
        b = block.strip()
        if not (b.startswith(RED) or b.startswith(YELLOW)):
            continue  # шапка сервиса, «Проблемных чатов не найдено» и т.п.
        color = RED if b.startswith(RED) else YELLOW
        head = re.sub(r"^[🔴🟡\s*_#]+", "", b.split("\n", 1)[0])
        num = re.match(r"(\d{3})-0\d", head)
        us = head.upper().startswith("US") or bool(num and num.group(0) in OLD_US)
        chats.append(Chat(color, us, b))
    return chats


async def review(chats: list[Chat], answerer, model: str | None) -> list[Chat]:
    """Вторая проверка 🟡: убираем чаты без явной угрозы (вопрос клиента, рутина).

    🔴 не трогаем. Если Claude недоступен или ответил непонятно — оставляем всё как есть.
    """
    yellow = [c for c in chats if c.color == YELLOW]
    if not yellow or answerer is None:
        return chats
    try:
        verdict = await answerer.review_wa_chats([c.raw for c in yellow], model=model)
        keep_ids = {int(i) for i in verdict.get("keep") or []}
        drops = {int(d.get("id")): str(d.get("reason") or "") for d in verdict.get("drop") or []}
    except Exception:  # noqa: BLE001
        logging.exception("Дайджест: проверка жёлтых чатов не удалась — оставляю все")
        return chats
    dropped = set()
    for i, c in enumerate(yellow, 1):
        # Убираем только то, что явно помечено «убрать» и не помечено «оставить».
        if i in drops and i not in keep_ids:
            dropped.add(id(c))
            logging.info("Дайджест: жёлтый чат скрыт (%s): %s", drops[i], c.raw.split("\n", 1)[0][:120])
    return [c for c in chats if id(c) not in dropped]


CHAT_NUM_RE = re.compile(r"((?:US)?\d{3,4}(?:/\d{2,4})?-0\d)", re.IGNORECASE)


def _tag(raw: str, stages: dict[str, str] | None) -> str:
    """После номера проекта в первой строке чата — «(дизайн)» / «(реализация)»."""
    if not stages:
        return raw
    from app.digest_asana import stage_for

    head, _, rest = raw.partition("\n")
    m = CHAT_NUM_RE.search(head)
    st = stage_for(m.group(1), stages) if m else None
    if not st:
        return raw
    # Пометка — после названия чата, перед « — суть проблемы» (или в конце строки).
    cut = min((i for i in (head.find(" — ", m.end()), head.find(" - ", m.end())) if i != -1), default=len(head))
    head = head[:cut].rstrip() + f" ({st})" + head[cut:]
    return head + ("\n" + rest if rest else "")


def render(chats: list[Chat] | None, who: str, stages: dict[str, str] | None = None) -> list[str]:
    """Строки блока (HTML). who: alexander (только ОАЭ) / nikolay (ОАЭ, США) / ivan (США, ОАЭ)."""
    if chats is None:
        return ["💬 <b>ЧАТЫ WHATSAPP</b>", "Блок WhatsApp недоступен, проверьте контейнер wa-collector"]
    markets = [("uae", "🇦🇪 <b>ОАЭ</b>")]
    if who == "nikolay":
        markets = [("uae", "🇦🇪 <b>ОАЭ</b>"), ("us", "🇺🇸 <b>США</b>")]
    elif who == "ivan":
        markets = [("us", "🇺🇸 <b>США</b>"), ("uae", "🇦🇪 <b>ОАЭ</b>")]
    shown = [c for c in chats if ("us" if c.us else "uae") in {k for k, _ in markets}]
    red = sum(1 for c in shown if c.color == RED)
    yellow = len(shown) - red
    out = [f"💬 <b>ЧАТЫ WHATSAPP — проблемных чатов: {len(shown)}</b> ({RED} {red}, {YELLOW} {yellow})"]
    for key, label in markets:
        part = [c for c in shown if ("us" if c.us else "uae") == key]
        part.sort(key=lambda c: 0 if c.color == RED else 1)
        if len(markets) > 1:
            out += ["", label]
        if not part:
            out.append("Проблемных чатов не найдено")
            continue
        for c in part:
            out += ["", render_report(_tag(c.raw, stages))]
    return out
