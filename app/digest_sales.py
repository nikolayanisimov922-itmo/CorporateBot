"""Утренний дайджест → блок «💼 Продажи».

Часть 1 — таблица «IO Design Master Dashboard» (SALES_SHEET_ID):
  лист «Сделки» — одна строка = договор (новый клиент или допродажа);
  лист «Продажи» — месячные блоки по рынкам с планом.
Бот запоминает состояние «Сделок» на момент прошлого дайджеста получателя и пишет
только изменения:
  🆕 новый договор на подписании (оплаты ещё нет);
  ✅ оплата пришла — проект берём в работу (или договор сразу пришёл оплаченным);
  💵 доплата по уже оплаченному договору;
  ❌/⏸ договор Lost / Postponed;
  📝 новый комментарий (столбец «Комментарий»).
События группируются: сначала новые продажи, потом допродажи (столбец «Тип сделки»).
После изменений — план/факт текущего месяца по рынку. Нет изменений — нет и части
«Таблица». Часть 2 (amoCRM) — позже.

«Получено оплат» > 0 — главный признак: деньги пришли, проект в работе. Пусто или текст
(«позже», «ждём») — договор пока только на подписании.

Читаем под bot@ (OAuth, тот же token.json, что для сценариев), если не вышло —
сервисным аккаунтом. Всё здесь, кроме read_sheet, — без сети.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field

DEALS_WS = "Сделки"
SALES_WS = "Продажи"
EPOCH = dt.date(1899, 12, 30)  # нулевой день серийных дат Google Таблиц
MONTHS_UP = ["ЯНВАРЬ", "ФЕВРАЛЬ", "МАРТ", "АПРЕЛЬ", "МАЙ", "ИЮНЬ", "ИЮЛЬ", "АВГУСТ",
             "СЕНТЯБРЬ", "ОКТЯБРЬ", "НОЯБРЬ", "ДЕКАБРЬ"]
MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
              "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MARKETS = {"dubai": "Dubai", "usa": "USA"}
STOP_STATUS = {"lost": "❌ Договор отменён (Lost)", "postponed": "⏸ Договор отложен (Postponed)"}


# --- чтение -------------------------------------------------------------------------------

def read_sheet(sheet_id: str, token_path: str, sheets=None) -> dict[str, list[list]]:
    """{лист: строки} для «Сделки» и «Продажи». Блокирующий вызов.

    Числа — как числа, даты — серийными числами (не зависят от формата в таблице).
    """
    ranges = [f"'{DEALS_WS}'", f"'{SALES_WS}'"]
    params = {"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"}
    try:
        from app.scenario_drive import credentials

        from googleapiclient.discovery import build

        svc = build("sheets", "v4", credentials=credentials(token_path), cache_discovery=False)
        resp = svc.spreadsheets().values().batchGet(spreadsheetId=sheet_id, ranges=ranges, **params).execute()
    except Exception as err:  # noqa: BLE001
        if sheets is None:
            raise
        logging.warning("Продажи: bot@ не прочитал таблицу (%s) — читаю сервисным аккаунтом", err)
        resp = sheets.spreadsheet(sheet_id).values_batch_get(ranges=ranges, params=params)
    vrs = resp.get("valueRanges", [])
    return {DEALS_WS: vrs[0].get("values", []) if vrs else [],
            SALES_WS: vrs[1].get("values", []) if len(vrs) > 1 else []}


# --- разбор ---------------------------------------------------------------------------------

def _s(v) -> str:
    return str(v).strip() if v is not None else ""


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = _s(v).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return float(s) if s else None
    except ValueError:
        return None  # «позже», «ждем», #REF! и т.п.


def _date(v) -> dt.date | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return EPOCH + dt.timedelta(days=int(v))
    s = _s(v)
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


@dataclass
class Deal:
    key: str
    number: str
    location: str
    market: str  # dubai / usa / ""
    signed: dt.date | None
    source: str
    service: str
    upsale: bool
    manager: str
    amount: float | None  # AED
    amount_raw: str = ""  # сумма как в таблице, если в AED перевести нельзя
    comment: str = ""
    paid: float = 0.0  # AED, 0 — оплат нет
    status: str = ""

    @property
    def title(self) -> str:
        return f"{self.number} · {self.location}" if self.location else self.number


COLS = {
    "number": "№ договора", "location": "Локация", "market": "Рынок сделки", "signed": "Дата подписания",
    "source": "Источник", "service": "Услуга", "type": "Тип сделки", "manager": "Менеджер",
    "currency": "Валюта", "amount_raw": "Сумма договора", "rate": "Курс к AED", "amount": "Сумма AED",
    "paid": "Получено оплат AED", "status": "Статус", "comment": "Комментарий",
}


def parse_deals(rows: list[list]) -> list[Deal]:
    head_i = next((i for i, r in enumerate(rows) if any(_s(c) == "№ договора" for c in r)), None)
    if head_i is None:
        raise ValueError("на листе «Сделки» не найдена шапка со столбцом «№ договора»")
    head = [_s(c) for c in rows[head_i]]
    idx = {k: head.index(v) for k, v in COLS.items() if v in head}
    if "number" not in idx or "paid" not in idx:
        raise ValueError("на листе «Сделки» нет столбца «№ договора» или «Получено оплат AED»")

    def cell(r, k):
        i = idx.get(k)
        return r[i] if i is not None and i < len(r) else None

    out, seen = [], {}
    for r in rows[head_i + 1:]:
        number = _s(cell(r, "number"))
        if not number:
            continue
        service, kind = _s(cell(r, "service")), _s(cell(r, "type"))
        base = f"{number.upper()}|{service.casefold()}|{kind.casefold()}"
        seen[base] = seen.get(base, 0) + 1
        amount = _num(cell(r, "amount"))
        if amount is None:
            raw, rate = _num(cell(r, "amount_raw")), _num(cell(r, "rate"))
            cur = _s(cell(r, "currency")).upper()
            if raw is not None and (rate is not None or cur == "AED"):
                amount = raw * (rate or 1.0)
        m = _s(cell(r, "market")).casefold()
        out.append(Deal(
            key=base if seen[base] == 1 else f"{base}#{seen[base]}",
            number=number, location=_s(cell(r, "location")),
            market=m if m in MARKETS else "", signed=_date(cell(r, "signed")),
            source=_s(cell(r, "source")), service=service, upsale=kind.casefold() == "upsale",
            manager=_s(cell(r, "manager")), amount=amount,
            paid=max(_num(cell(r, "paid")) or 0.0, 0.0), status=_s(cell(r, "status")),
            amount_raw="" if amount is not None else _s(cell(r, "amount_raw")),
            comment=_s(cell(r, "comment")),
        ))
    return out


@dataclass
class Plan:
    deals: float | None = None
    amount: float | None = None
    up_deals: float | None = None  # «План допродаж» — если добавят в таблицу
    up_amount: float | None = None


def parse_plans(rows: list[list], year: int, month: int) -> dict[str, Plan]:
    """План месяца по рынкам с листа «Продажи»: {dubai|usa: Plan}."""
    title = f"{MONTHS_UP[month - 1]} {year}"
    out: dict[str, Plan] = {}
    inside, market = False, None
    for r in rows:
        a = _s(r[0]) if r else ""
        up = a.upper()
        if re.fullmatch(r"[А-ЯЁ]+ \d{4}", up):
            if inside:
                break
            inside = up == title
            continue
        if not inside:
            continue
        mm = re.match(r"РЫНОК:\s*(\w+)", up)
        if mm:
            market = mm.group(1).casefold()
            out.setdefault(market, Plan())
            continue
        if market is None or not up.startswith("ПЛАН"):
            continue
        v = _num(r[1]) if len(r) > 1 else None
        low = a.casefold()
        p = out[market]
        if "допрод" in low:
            if "сумм" in low:
                p.up_amount = v
            else:
                p.up_deals = v
        elif "сумм" in low:
            p.amount = v
        elif "договор" in low:
            p.deals = v
    return out


# --- изменения ------------------------------------------------------------------------------

def snapshot(deals: list[Deal]) -> dict:
    return {"deals": {d.key: {"paid": d.paid, "status": d.status.casefold(), "comment": d.comment} for d in deals}}


def _money(v: float | None) -> str:
    return "—" if v is None else f"{round(v):,}".replace(",", " ") + " AED"


def _pct(a: float | None, b: float | None) -> str:
    return f" ({round(a / b * 100)}%)" if a is not None and b else ""


def _deal_lines(d: Deal) -> list[str]:
    import html

    kind = "допродажа" if d.upsale else "новый клиент"
    head = f"<b>{html.escape(d.title)}</b>"
    info = " · ".join(x for x in [d.service, kind] if x)
    who = " · ".join(x for x in [d.manager, f"источник {d.source}" if d.source else ""] if x)
    if d.amount is None and _num(d.amount_raw) is not None:
        money = f"договор {round(_num(d.amount_raw)):,} (валюта не указана)".replace(",", " ")
    else:
        money = f"договор {_money(d.amount)}"
    if d.paid:
        money += f" · оплачено {_money(d.paid)}{_pct(d.paid, d.amount)}"
    out = [head, html.escape(info), html.escape(f"{who} · {money}" if who else money)]
    if d.comment:
        out.append("💬 " + html.escape(d.comment[:400]))
    return out


def changes(deals: list[Deal], prev: dict | None) -> list[tuple[str, bool, list[str]]]:
    """[(рынок, допродажа?, строки события)] — что изменилось с прошлого снимка."""
    if prev is None:
        return []
    old = prev.get("deals") or {}
    out = []
    for d in deals:
        o = old.get(d.key)
        lines = None
        if o is None:
            if d.paid > 0:
                lines = ["🆕✅ Новый договор, оплата уже пришла — <b>берём в работу</b>"] + _deal_lines(d)
            else:
                lines = ["🆕 Новый договор на подписании, оплаты пока нет"] + _deal_lines(d)
        elif o.get("paid", 0) <= 0 < d.paid:
            lines = ["✅ Пришла оплата — <b>берём в работу</b>"] + _deal_lines(d)
        elif d.paid > o.get("paid", 0) > 0:
            lines = [f"💵 Доплата: {_money(o['paid'])} → {_money(d.paid)}"] + _deal_lines(d)
        elif d.status.casefold() in STOP_STATUS and o.get("status") != d.status.casefold():
            lines = [STOP_STATUS[d.status.casefold()]] + _deal_lines(d)
        elif d.comment and o.get("comment") is not None and d.comment != o.get("comment"):
            lines = ["📝 Новый комментарий"] + _deal_lines(d)
        if lines:
            out.append((d.market, d.upsale, lines))
    return out


@dataclass
class Fact:
    new: int = 0
    new_amount: float = 0.0
    up: int = 0
    up_amount: float = 0.0
    paid: float = 0.0
    no_amount: list[str] = field(default_factory=list)


def facts(deals: list[Deal], year: int, month: int) -> dict[str, Fact]:
    out: dict[str, Fact] = {}
    for d in deals:
        if not d.signed or (d.signed.year, d.signed.month) != (year, month) or not d.market:
            continue
        if d.status.casefold() == "lost":
            continue
        f = out.setdefault(d.market, Fact())
        if d.upsale:
            f.up += 1
            f.up_amount += d.amount or 0.0
        else:
            f.new += 1
            f.new_amount += d.amount or 0.0
        if d.amount is None:
            f.no_amount.append(d.number)
        f.paid += d.paid
    return out


def _cnt(fact: float, plan: float | None) -> str:
    return f"{fact:g} из {plan:g}" if plan else f"{fact:g}"


def plan_fact(market: str, plan: Plan | None, fact: Fact | None, month: int) -> list[str]:
    plan, fact = plan or Plan(), fact or Fact()
    lines = [f"📈 <b>{MONTHS_NOM[month - 1]} · {MARKETS.get(market, market)}</b>"]
    lines.append(
        f"Новые клиенты: {_cnt(fact.new, plan.deals)} договоров · "
        + (f"{_money(fact.new_amount)} из {_money(plan.amount)}{_pct(fact.new_amount, plan.amount)}"
           if plan.amount else _money(fact.new_amount))
    )
    up = f"Допродажи: {_cnt(fact.up, plan.up_deals)} · " + (
        f"{_money(fact.up_amount)} из {_money(plan.up_amount)}{_pct(fact.up_amount, plan.up_amount)}"
        if plan.up_amount else _money(fact.up_amount))
    if not plan.up_deals and not plan.up_amount:
        up += " (плана в таблице нет)"
    lines.append(up)
    lines.append(f"Получено оплат по договорам месяца: {_money(fact.paid)}")
    if fact.no_amount:
        lines.append("Без суммы в AED: " + ", ".join(fact.no_amount))
    return lines


def render(data: dict[str, list[list]], prev: dict | None, today: dt.date) -> tuple[list[str], dict]:
    """Строки части «Таблица продаж» (пусто — изменений нет) и новый снимок."""
    deals = parse_deals(data.get(DEALS_WS) or [])
    snap = snapshot(deals)
    plans = parse_plans(data.get(SALES_WS) or [], today.year, today.month)
    fact = facts(deals, today.year, today.month)
    if prev is None:
        lines = ["📋 <b>Таблица продаж</b> подключена. Новые договоры и оплаты — со следующего дайджеста."]
        for m in MARKETS:
            if (plans.get(m) and (plans[m].deals or plans[m].amount)) or m in fact:
                lines += [""] + plan_fact(m, plans.get(m), fact.get(m), today.month)
        return lines, snap
    return events_block(deals, prev, plans, fact, today.month), snap


def events_block(deals: list[Deal], prev: dict, plans: dict[str, Plan], fact: dict[str, Fact],
                 month: int) -> list[str]:
    """События с прошлого снимка (сначала новые продажи, потом допродажи) + план/факт затронутых рынков."""
    ev = changes(deals, prev)
    if not ev:
        return []
    lines = ["📋 <b>Таблица продаж</b>"]
    for up, title in ((False, "Новые продажи"), (True, "Допродажи")):
        group = [ls for _, u, ls in ev if u == up]
        if group:
            lines += ["", f"<b>{title}</b>"]
            for ls in group:
                lines += [""] + ls
    touched = [m for m in MARKETS if any(mk == m for mk, _, _ in ev)]
    for m in touched:
        lines += [""] + plan_fact(m, plans.get(m), fact.get(m), month)
    return lines


def context(data: dict[str, list[list]], today: dt.date) -> str:
    """Все договоры и план/факт — для чата «Задать вопрос по дайджесту»."""
    import html
    import re as _re

    deals = parse_deals(data.get(DEALS_WS) or [])
    rows = [
        f"- {d.title} | {MARKETS.get(d.market, d.market or '—')} | подписан {d.signed or '—'} | {d.service} | "
        f"{'допродажа' if d.upsale else 'новый клиент'} | {d.manager} | {d.source} | договор {_money(d.amount)} | "
        f"оплачено {_money(d.paid) if d.paid else 'нет'} | статус {d.status or '—'}"
        + (f" | комментарий: {d.comment}" if d.comment else "")
        for d in deals
    ]
    plans = parse_plans(data.get(SALES_WS) or [], today.year, today.month)
    fact = facts(deals, today.year, today.month)
    pf = []
    for m in MARKETS:
        pf += plan_fact(m, plans.get(m), fact.get(m), today.month)
    plain = html.unescape(_re.sub(r"<[^>]+>", "", "\n".join(pf)))
    return "Договоры (лист «Сделки»):\n" + "\n".join(rows) + "\n\nПлан/факт текущего месяца:\n" + plain
