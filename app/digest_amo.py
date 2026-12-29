"""Утренний дайджест → «💼 Продажи» → часть «📊 amoCRM» (воронка Lead funnel, только чтение).

Правила (согласовано с руководителем, 29.12):
  • Новые лиды — созданные в окне дайджеста, кроме «Неразобранного», поставщиков (STATUS =
    SUPPLIER) и соискателей (STATUS = LOOKING FOR A JOB).
  • Квалифицированные — перешли за окно в «Sales qualified» или дальше по работе (из
    Неразобранного / Not answering / Negotiation). Изменение «+N», с именами.
  • MQL / SQL — по полю Qualification: сколько сделок получили отметку за окно.
  • В работе — этапы от NEGOTIATION IN PROGRESS до Contract in Progress включительно
    (Not answering, Contract SIGNED, Postponed не входят). Бюджет — стандартное поле «Бюджет».
    Сравнение с прошлым дайджестом — по снимку rec["amo"].
  • Подписан договор — перешли в Contract SIGNED; выпали из работы — закрыты из рабочих этапов.
Воронка USA не трогаем.
"""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field

from app.amocrm import AmoClient

FUNNEL = 9002294
UNSORTED = 72553394
NOT_ANSWERING = 72647954
NEGOTIATION = 82751022
SALES_QUALIFIED = 85180686
WORK = [  # по порядку воронки
    (NEGOTIATION, "Negotiation"),
    (SALES_QUALIFIED, "Sales qualified"),
    (84828862, "Meeting scheduled"),
    (91361770, "Proposal in progress"),
    (72647702, "CP sent"),
    (91361778, "CP discussion"),
    (72603842, "Contract in Progress"),
]
WORK_IDS = {sid for sid, _ in WORK}
QUALIFIED = WORK_IDS - {NEGOTIATION}  # Sales qualified и дальше
BEFORE_QUAL = {UNSORTED, NOT_ANSWERING, NEGOTIATION}
CONTRACT_SIGNED = 76974686
LOST = 143
F_QUALIFICATION = 565903
F_STATUS = 559963  # причина закрытия: REJECTED, SUPPLIER, LOOKING FOR A JOB…
NOT_SALES = {"SUPPLIER", "LOOKINGFORAJOB"}
LEAD_URL = "https://{domain}/leads/detail/{id}"


def _norm(s: str) -> str:
    return "".join(str(s or "").upper().split())


def _cf(lead: dict, fid: int) -> str:
    for cf in lead.get("custom_fields_values") or []:
        if cf.get("field_id") == fid:
            return ", ".join(str(v.get("value")) for v in cf.get("values") or [] if v.get("value") not in (None, ""))
    return ""


def _status_after(ev: dict) -> tuple[int | None, int | None]:
    for v in ev.get("value_after") or []:
        st = v.get("lead_status") or {}
        if st:
            return st.get("pipeline_id"), st.get("id")
    return None, None


def _status_before(ev: dict) -> tuple[int | None, int | None]:
    for v in ev.get("value_before") or []:
        st = v.get("lead_status") or {}
        if st:
            return st.get("pipeline_id"), st.get("id")
    return None, None


def _qual_after(ev: dict) -> str:
    for v in ev.get("value_after") or []:
        cfv = v.get("custom_field_value") or {}
        if cfv:
            return _norm(cfv.get("text") or cfv.get("value") or "")
    return ""


@dataclass
class AmoDay:
    new: list[dict] = field(default_factory=list)
    new_not_sales: int = 0
    qualified: list[dict] = field(default_factory=list)
    mql: int = 0
    sql: int = 0
    signed: list[dict] = field(default_factory=list)
    lost: list[dict] = field(default_factory=list)
    work: dict[int, list[dict]] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)


async def collect(api: AmoClient, since_ts: int) -> AmoDay:
    day = AmoDay()
    work_params = []
    for i, (sid, _) in enumerate(WORK):
        work_params += [(f"filter[statuses][{i}][pipeline_id]", FUNNEL), (f"filter[statuses][{i}][status_id]", sid)]
    work = await api.get_all("/leads", "leads", work_params + [("with", "contacts")])
    created = await api.get_all("/leads", "leads", [("filter[pipeline_id]", FUNNEL),
                                                     ("filter[created_at][from]", since_ts), ("with", "contacts")])
    status_ev = await api.get_all("/events", "events", [("filter[type]", "lead_status_changed"),
                                                        ("filter[created_at][from]", since_ts)], limit=100)
    qual_ev = await api.get_all("/events", "events", [("filter[type]", f"custom_field_{F_QUALIFICATION}_value_changed"),
                                                      ("filter[created_at][from]", since_ts)], limit=100)
    leads = {l["id"]: l for l in work + created}
    need = {e.get("entity_id") for e in status_ev + qual_ev} - set(leads)
    need = [i for i in need if i]
    for k in range(0, len(need), 100):
        chunk = [("filter[id][]", i) for i in need[k:k + 100]] + [("with", "contacts")]
        for l in await api.get_all("/leads", "leads", chunk, max_pages=2):
            leads[l["id"]] = l

    for sid, _ in WORK:
        day.work[sid] = []
    for l in work:
        if l.get("pipeline_id") == FUNNEL and l.get("status_id") in WORK_IDS:
            day.work[l["status_id"]].append(l)

    for l in created:
        if l.get("pipeline_id") != FUNNEL or l.get("status_id") == UNSORTED:
            continue
        if _norm(_cf(l, F_STATUS)) in NOT_SALES:
            day.new_not_sales += 1
            continue
        day.new.append(l)

    seen_q, seen_s, seen_l = set(), set(), set()
    for ev in sorted(status_ev, key=lambda e: e.get("created_at") or 0):
        lid = ev.get("entity_id")
        pa, sa = _status_after(ev)
        pb, sb = _status_before(ev)
        lead = leads.get(lid)
        if pa != FUNNEL or lead is None:
            continue
        if sa in QUALIFIED and (pb != FUNNEL or sb in BEFORE_QUAL) and lid not in seen_q:
            seen_q.add(lid)
            day.qualified.append(lead)
        elif sa == CONTRACT_SIGNED and lid not in seen_s:
            seen_s.add(lid)
            day.signed.append(lead)
        elif sa == LOST and pb == FUNNEL and sb in WORK_IDS and lid not in seen_l:
            seen_l.add(lid)
            day.lost.append(lead)

    last_q: dict[int, str] = {}
    for ev in sorted(qual_ev, key=lambda e: e.get("created_at") or 0):
        lead = leads.get(ev.get("entity_id"))
        if lead is not None and lead.get("pipeline_id") == FUNNEL:
            last_q[lead["id"]] = _qual_after(ev)
    day.mql = sum(1 for v in last_q.values() if v == "MQL")
    day.sql = sum(1 for v in last_q.values() if v == "SQL")

    # Имена клиентов: название сделки, а если там «Сделка #…» — имя основного контакта.
    shown = day.qualified + day.signed + day.lost
    cids = {}
    for l in shown:
        cs = (l.get("_embedded") or {}).get("contacts") or []
        main = next((c for c in cs if c.get("is_main")), cs[0] if cs else None)
        if main:
            cids[l["id"]] = main["id"]
    contact_name = {}
    ids = sorted(set(cids.values()))
    for k in range(0, len(ids), 100):
        for c in await api.get_all("/contacts", "contacts", [("filter[id][]", i) for i in ids[k:k + 100]], max_pages=2):
            contact_name[c["id"]] = c.get("name") or ""
    for l in shown:
        name = (l.get("name") or "").strip()
        if not name or name.lower().startswith(("сделка #", "заявка от", "lead #")):
            name = contact_name.get(cids.get(l["id"]), "") or name or f"#{l['id']}"
        day.names[l["id"]] = name
    logging.info("amoCRM: запросов %d", api.calls)
    return day


def _deals(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} сделка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} сделки"
    return f"{n} сделок"


def _money(v: float) -> str:
    return f"{round(v):,}".replace(",", " ") + " AED"


def _delta(now: float, before: float | None, money: bool = False) -> str:
    if before is None or round(now) == round(before):
        return ""
    d = now - before
    sign = "+" if d > 0 else "−"
    return f" ({sign}{_money(abs(d)) if money else round(abs(d))})"


def render(day: AmoDay, prev: dict | None, domain: str) -> tuple[list[str], dict]:
    """Строки части «amoCRM» и снимок (сделок в работе и бюджет) для следующего раза."""
    def link(l: dict, extra: str = "") -> str:
        url = LEAD_URL.format(domain=domain, id=l["id"])
        return f'<a href="{url}">{html.escape(day.names.get(l["id"]) or "#" + str(l["id"]))}</a>{extra}'

    def budget(l: dict) -> str:
        return f" ({_money(l['price'])})" if l.get("price") else ""

    lines = ["📊 <b>amoCRM · Lead funnel</b>"]
    new_line = f"Новые лиды: {len(day.new)}"
    if day.new_not_sales:
        new_line += f" (ещё {day.new_not_sales} — поставщики и соискатели, не считаем)"
    lines.append(new_line)
    q = f"Квалифицированы (Sales qualified): +{len(day.qualified)}"
    if day.qualified:
        q += " — " + ", ".join(link(l, budget(l)) for l in day.qualified[:15])
        if len(day.qualified) > 15:
            q += f" и ещё {len(day.qualified) - 15}"
    lines.append(q)
    lines.append(f"Отметки Qualification: MQL +{day.mql} · SQL +{day.sql}")
    if day.signed:
        lines.append("✍️ Подписан договор: " + ", ".join(link(l, budget(l)) for l in day.signed))
    if day.lost:
        lines.append("❌ Выпали из работы: " + ", ".join(
            link(l, f" — {html.escape(_cf(l, F_STATUS))}" if _cf(l, F_STATUS) else "") for l in day.lost[:10]))

    work_all = [l for ls in day.work.values() for l in ls]
    count = len(work_all)
    with_budget = [l for l in work_all if l.get("price")]
    total = float(sum(l["price"] for l in with_budget))
    prev = prev or {}
    lines += ["", f"<b>В работе</b> (Negotiation → Contract in Progress): {_deals(count)}{_delta(count, prev.get('count'))}"]
    lines.append(f"Бюджет: {_money(total)}{_delta(total, prev.get('budget'), money=True)} · указан у {len(with_budget)} из {count}")
    lines.append(" · ".join(f"{name} {len(day.work.get(sid, []))}" for sid, name in WORK))
    return lines, {"count": count, "budget": total}
