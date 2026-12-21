"""Команда /people (только админ): справочник сотрудников ↔ Asana.

Показывает, найден ли каждый сотрудник в Asana (по почте, gid или имени), и предлагает
пары «сотрудник ↔ личный проект» из портфеля «Планерки топ-менеджмента». Николай
проверяет пары, после этого gid проектов вписываются в app/people.py
(personal_project_gid). Asana только читаем.
"""
from __future__ import annotations

import html
import re

from app.asana_assistant import resolve_person, users
from app.asana_client import AsanaClient
from app.people import ALL_PEOPLE, Person, match_people

PORTFOLIO_QUERY = "Планерки"
PORTFOLIO_NAME = "планерки топ-менеджмента"
# Слова в названиях личных проектов, которые не являются именем: «Polina Tasks», «Aleksandr CEO».
_NOT_NAME = {"tasks", "task", "ceo", "задачи", "personal", "личные", "the"}


async def find_portfolio(api: AsanaClient, ws: str) -> dict | None:
    found = await api.get_one(f"/workspaces/{ws}/typeahead", {
        "resource_type": "portfolio", "query": PORTFOLIO_QUERY, "count": 20, "opt_fields": "name"})
    found = found if isinstance(found, list) else []
    norm = lambda s: re.sub(r"\s+", " ", (s or "").casefold().replace("ё", "е")).strip()  # noqa: E731
    exact = [p for p in found if norm(p.get("name")) == PORTFOLIO_NAME]
    return (exact or found or [None])[0]


async def portfolio_projects(api: AsanaClient, gid: str) -> list[dict]:
    items = await api.get_all(f"/portfolios/{gid}/items", {"opt_fields": "name,resource_type"})
    return [i for i in items if i.get("resource_type", "project") == "project"]


def pair_projects(projects: list[dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """{ключ сотрудника: [проекты]} и проекты, для которых человек не нашёлся."""
    pairs: dict[str, list[dict]] = {}
    orphans: list[dict] = []
    for pr in projects:
        words = [w for w in re.findall(r"[^\W\d_]+", pr.get("name") or "") if w.casefold() not in _NOT_NAME]
        hits = match_people(" ".join(words))
        if len(hits) == 1:
            pairs.setdefault(hits[0].key, []).append(pr)
        else:
            orphans.append(pr)
    return pairs, orphans


async def people_report(token: str, ws: str) -> str:
    async with AsanaClient(token) as api:
        us = await users(api, ws)
        me = await api.get_one("/users/me", {"opt_fields": "name,email"})
        lines = [f"👥 <b>Справочник сотрудников</b> (в Asana пользователей: {len(us)})",
                 f"🔑 Ключ ASANA_TOKEN принадлежит: {html.escape(me.get('name') or '?')} "
                 f"({html.escape(me.get('email') or 'почта скрыта')}), gid {me.get('gid', '?')}", ""]
        for p in ALL_PEOPLE:
            mark = "" if p.corporate_asana else " · только бот встреч"
            if not p.asana_name and not p.asana_gid:
                lines.append(f"— {p.name}: в Asana не ищем (только ставит задачи){mark}")
                continue
            u = await resolve_person(api, ws, p)
            if u:
                lines.append(f"✅ {p.name} → {html.escape(u.get('name') or '')}, gid {u['gid']}{mark}")
            else:
                how = f"почта {p.email}" if p.email else f"имя «{p.asana_name}»"
                first = (p.asana_name or p.name_en).split()[0].casefold()[:4]
                similar = [u.get("name") or "" for u in us if first in (u.get("name") or "").casefold()]
                hint = f"; похожие: {', '.join(similar[:5])}" if similar else ""
                lines.append(f"❌ {p.name}: не найден в Asana ({html.escape(how + hint)}){mark}")

        lines += ["", "📁 <b>Личные проекты</b>"]
        portfolio = await find_portfolio(api, ws)
        if not portfolio:
            lines.append("Портфель «Планерки топ-менеджмента» не найден. Возможно, у владельца "
                         "ключа Asana нет к нему доступа.")
            return "\n".join(lines)
        projects = await portfolio_projects(api, portfolio["gid"])
        lines.append(f"Портфель «{html.escape(portfolio.get('name') or '')}», проектов: {len(projects)}")
        pairs, orphans = pair_projects(projects)
        for p in ALL_PEOPLE:
            prs = pairs.get(p.key, [])
            saved = f" (в справочнике: {p.personal_project_gid})" if p.personal_project_gid else ""
            if len(prs) == 1:
                lines.append(f"• {p.name} ← «{html.escape(prs[0]['name'])}» · {prs[0]['gid']}{saved}")
            elif prs:
                names = "; ".join(f"«{html.escape(x['name'])}» · {x['gid']}" for x in prs)
                lines.append(f"❓ {p.name} ← несколько: {names}{saved}")
            else:
                lines.append(f"— {p.name}: личного проекта нет{saved}")
        if orphans:
            lines += ["", "Проекты портфеля без пары:"]
            lines += [f"• «{html.escape(x.get('name') or '')}» · {x['gid']}" for x in orphans]
        lines += ["", "Проверьте пары и перешлите это сообщение в чат с Claude — он впишет "
                      "личные проекты в справочник."]
    return "\n".join(lines)


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Режем по строкам, чтобы уложиться в лимит Telegram."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


__all__ = ["people_report", "pair_projects", "split_message", "Person"]
