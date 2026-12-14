"""Утренний дайджест → блок «Мастер-таблица» (UAE и USA).

1) Деньги по договорам отдела разработки (дизайн), лист «Отдел разработки»:
   получено = сумма Paid; осталось = сумма max(Contract Total − Paid, 0) без отказов.
2) Изменения со снимка получателя:
   • статус проекта на листах отделов (дизайн / комплектация / стройка),
     переход в Completed — «завершён по дизайну/комплектации/стройке»;
   • оценка клиента (Client Satisfaction, «Общая таблица»), «Ниже среднего» — ⚠️ первой;
   • новые проекты в «Общей таблице» (+ «в Asana не заведён»).
"""
from __future__ import annotations

from dataclasses import dataclass

from app.digest_common import e, short_name, sort_key
from app.management_data import col, find_header, get_sheet, norm, to_num

DEPTS = [("Отдел разработки", "дизайн", "дизайну"), ("Отдел комплектации", "комплектация", "комплектации"),
         ("Отдел реализации", "стройка", "стройке")]
MARKETS = {"uae": ("🇦🇪", "ОАЭ", "AED"), "usa": ("🇺🇸", "США", "$")}


def _money(x: float, cur: str) -> str:
    s = f"{round(x):,}".replace(",", " ")
    return f"${s}" if cur == "$" else f"{s} {cur}"


def _rows(rows: list[list], must: list[str]):
    hit = find_header(rows, must)
    if not hit:
        return None, []
    h, heads = hit
    return heads, rows[h + 1:]


def _cell(r: list, i: int | None):
    return r[i] if i is not None and i < len(r) else None


def _txt(v) -> str:
    return " ".join(str(v if v is not None else "").split())


def _rejected(status: str) -> bool:
    n = norm(status)
    return any(k in n for k in ("reject", "refus", "отказ"))


@dataclass
class Market:
    key: str
    received: float
    remaining: float
    statuses: dict  # отдел → {номер: статус}
    sat: dict  # номер → оценка
    names: dict  # номер → название
    types: dict  # номер → тип


def parse_market(key: str, data: dict) -> Market:
    received = remaining = 0.0
    statuses, sat, names, types = {}, {}, {}, {}
    for sheet, dept, _ in DEPTS:
        heads, body = _rows(get_sheet(data, sheet), ["project number"])
        if heads is None:
            continue
        c_num, c_st = col(heads, "project number"), col(heads, "project status")
        c_name = col(heads, "project name")
        c_ct, c_paid = col(heads, "contract total"), col(heads, "paid", exact=True)
        st = statuses.setdefault(dept, {})
        for r in body:
            num = _txt(_cell(r, c_num))
            if not num:
                continue
            status = _txt(_cell(r, c_st))
            st[num] = status
            names.setdefault(num, _txt(_cell(r, c_name)))
            if sheet == "Отдел разработки":
                paid = to_num(_cell(r, c_paid)) or 0.0
                ct = to_num(_cell(r, c_ct)) or 0.0
                received += paid
                if not _rejected(status):
                    remaining += max(ct - paid, 0.0)
    heads, body = _rows(get_sheet(data, "Общая таблица"), ["project number", "project status"])
    if heads is not None:
        c_num, c_name = col(heads, "project number"), col(heads, "project name")
        c_sat, c_type = col(heads, "client satisfaction", "satisfaction"), col(heads, "project type")
        for r in body:
            num = _txt(_cell(r, c_num))
            if not num:
                continue
            names[num] = _txt(_cell(r, c_name)) or names.get(num, "")
            sat[num] = _txt(_cell(r, c_sat))
            types[num] = _txt(_cell(r, c_type))
    return Market(key, received, remaining, statuses, sat, names, types)


def snapshot(m: Market) -> dict:
    return {"statuses": m.statuses, "sat": m.sat, "numbers": sorted(m.sat or m.names)}


def render(
    markets: dict[str, Market | None],
    snaps: dict | None,
    us_first: bool,
    asana_numbers: set[str] | None,
) -> tuple[list[str], list[str], dict]:
    """(строки денег, строки изменений, новый снимок). None в markets — таблица недоступна."""
    order = ["usa", "uae"] if us_first else ["uae", "usa"]
    money, warn, changes, new_snap = [], [], [], {}
    for key in order:
        flag, label, cur = MARKETS[key]
        m = markets.get(key)
        if m is None:
            money.append(f"{label}: мастер-таблица {'UAE' if key == 'uae' else 'USA'} недоступна")
            if snaps and key in snaps:
                new_snap[key] = snaps[key]  # не теряем снимок из-за временного сбоя
            continue
        money.append(f"{label}: получено {_money(m.received, cur)} · осталось получить {_money(m.remaining, cur)}")
        new_snap[key] = snapshot(m)
        old = (snaps or {}).get(key)
        if old is None:
            continue  # первый взгляд на таблицу — изменений ещё нет
        lines: dict[str, list[str]] = {}
        bad: set[str] = set()
        for _, dept, dept_dat in DEPTS:
            was, now = old.get("statuses", {}).get(dept, {}), m.statuses.get(dept, {})
            for num, st in now.items():
                prev = was.get(num)
                if prev is None or norm(prev) == norm(st) or not st:
                    continue
                if "completed" in norm(st) or "заверш" in norm(st):
                    lines.setdefault(num, []).append(f"✅ завершён по {dept_dat} ({e(prev)} → {e(st)})")
                elif _rejected(st):
                    lines.setdefault(num, []).append(f"отказ по {dept_dat} ({e(prev)} → {e(st)})")
                else:
                    lines.setdefault(num, []).append(f"{dept}: {e(prev or '—')} → {e(st)}")
        for num, s in m.sat.items():
            prev = old.get("sat", {}).get(num)
            if prev is not None and norm(prev) != norm(s) and (prev or s):
                lines.setdefault(num, []).insert(0, f"оценка клиента: {e(prev or '—')} → {e(s or '—')}")
                if "ниже" in norm(s):
                    bad.add(num)
        known = set(old.get("numbers", []))
        for num in m.sat or m.names:
            if known and num not in known:
                txt = f"новый проект в таблице ({e(m.types.get(num) or '—')})"
                if asana_numbers is not None and num.upper() not in asana_numbers:
                    txt += ", в Asana не заведён"
                lines.setdefault(num, []).append(txt)
        for num in sorted(lines, key=lambda n: sort_key(n)):
            # Стадию показывает лист: есть на листе комплектации/реализации → реализация,
            # только на листе разработки → дизайн.
            if any(num in m.statuses.get(d, {}) for d in ("комплектация", "стройка")):
                st = " (реализация)"
            elif num in m.statuses.get("дизайн", {}):
                st = " (дизайн)"
            else:
                st = ""
            text = f"{flag} {e(num)} {e(short_name(m.names.get(num, ''), num))}{st} — " + "; ".join(lines[num])
            (warn if num in bad else changes).append(("⚠️ " if num in bad else "• ") + text)
    return money, warn + changes, new_snap
