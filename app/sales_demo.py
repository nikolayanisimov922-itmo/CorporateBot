"""Пример раздела «💼 Продажи» на выдуманных данных — /sales_demo (админ). Ничего не читает и не сохраняет."""
from __future__ import annotations

import datetime as dt

from app import digest_amo as A
from app import digest_sales as S


def _deal(n, loc, up, amount, paid=0.0, status="Signed", comment="", day=10):
    return S.Deal(key=n, number=n, location=loc, market="dubai", signed=dt.date(2026, 12, day), source="Instagram",
                  service="Interior Design", upsale=up, manager="Ayana", amount=amount, paid=paid, status=status,
                  comment=comment)


def build(today: dt.date | None = None) -> str:
    today = today or dt.date(2026, 12, 30)
    before = [
        _deal("401-03", "Villa 12, Arabian Ranches 3", False, 95000),
        _deal("398-02", "Unit 1504, Marina Gate 2", True, 42000, paid=21000),
        _deal("395-03", "Office 7, Business Bay", False, 60000, comment="ждем решения"),
    ]
    after = [
        _deal("401-03", "Villa 12, Arabian Ranches 3", False, 95000, paid=47500),
        _deal("398-02", "Unit 1504, Marina Gate 2", True, 42000, paid=42000),
        _deal("395-03", "Office 7, Business Bay", False, 60000, comment="отправили смету, ждем ответ до пятницы"),
        _deal("404-03", "PH 3, Six Senses, The Palm", False, 180000, day=29),
        _deal("403-02", "Villa 5, Jumeirah Islands", True, 25000, paid=25000, day=29,
              comment="допродажа: комплектация мебелью"),
    ]
    plans = {"dubai": S.Plan(deals=5, amount=350000)}
    table = S.events_block(after, S.snapshot(before), plans, S.facts(after, today.year, today.month), today.month)

    L = lambda i, name, price=0, st=None: {"id": i, "name": name, "price": price, "pipeline_id": A.FUNNEL,
                                            "status_id": st, "custom_fields_values":
                                            [{"field_id": A.F_STATUS, "values": [{"value": "TOO EXPENSIVE"}]}]
                                            if st == A.LOST else []}
    day = A.AmoDay()
    day.new = [{"id": i} for i in range(6)]
    day.new_not_sales = 2
    day.qualified = [L(101, "Ezster", 120000), L(102, "Reda Hassan")]
    day.mql, day.sql = 3, 2
    day.signed = [L(103, "Villa 5, Jumeirah Islands", 25000)]
    day.lost = [L(104, "Jenny", st=A.LOST)]
    sizes = {A.NEGOTIATION: 21, A.SALES_QUALIFIED: 12, 84828862: 3, 91361770: 2, 72647702: 33, 91361778: 0, 72603842: 1}
    budgets = {A.SALES_QUALIFIED: [120000], 72647702: [70000] * 29, 72603842: [362993]}
    n = 1000
    for sid, cnt in sizes.items():
        prices = budgets.get(sid, [])
        day.work[sid] = [{"id": (n := n + 1), "price": prices[k] if k < len(prices) else 0} for k in range(cnt)]
    for l in day.qualified + day.signed + day.lost:
        day.names[l["id"]] = l["name"]
    amo, _ = A.render(day, {"count": 70, "budget": 2_400_000}, "ivanogienko.amocrm.ru")
    return "\n".join(["🧪 <b>ПРИМЕР на выдуманных данных</b>", "", "💼 <b>ПРОДАЖИ</b>", ""] + table + [""] + amo)
