"""amoCRM: клиент ТОЛЬКО НА ЧТЕНИЕ (API v4, долгосрочный токен).

В .env: AMOCRM_DOMAIN (ivanogienko.amocrm.ru) и AMOCRM_TOKEN (долгосрочный токен внешней
интеграции). В клиенте есть только GET — создать, изменить или удалить что-либо в amoCRM
через бота невозможно.

survey() — обзор для /amo_check: воронки и этапы с числом сделок, поля сделок и сколько
их заполнено, теги, бюджеты, свежие лиды, доступность примечаний (комментариев).
"""
from __future__ import annotations

import asyncio
import collections
import datetime as dt
import logging
import time

import aiohttp


class AmoError(Exception):
    pass


class AmoClient:
    def __init__(self, domain: str, token: str) -> None:
        domain = domain.strip().removeprefix("https://").removeprefix("http://").strip("/")
        self.base = f"https://{domain}/api/v4"
        self.token = token.strip()
        self._session: aiohttp.ClientSession | None = None
        self.calls = 0

    async def __aenter__(self) -> "AmoClient":
        self._session = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                     "User-Agent": "IODesignBot/1.0"},
            timeout=aiohttp.ClientTimeout(total=60),
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._session:
            await self._session.close()

    async def get(self, path: str, params: dict | list | None = None) -> dict:
        """GET; 204 (пусто) → {}. Лимит amoCRM — 7 запросов в секунду."""
        assert self._session is not None
        for attempt in range(4):
            self.calls += 1
            await asyncio.sleep(0.16)
            async with self._session.get(self.base + path, params=params or {}) as resp:
                if resp.status == 204:
                    return {}
                if resp.status == 200:
                    return await resp.json(content_type=None)
                text = (await resp.text())[:300]
                if resp.status == 401:
                    raise AmoError("amoCRM: токен не подходит (401). Проверьте AMOCRM_TOKEN и AMOCRM_DOMAIN.")
                if resp.status == 403:
                    raise AmoError(f"amoCRM: нет прав (403): {text}")
                if resp.status in (429, 500, 502, 503, 504):
                    await asyncio.sleep((5, 15, 30, 30)[attempt])
                    continue
                raise AmoError(f"amoCRM {path}: HTTP {resp.status}: {text}")
        raise AmoError(f"amoCRM {path}: не ответил после повторов")

    async def get_all(self, path: str, key: str, params: dict | None = None, max_pages: int = 40,
                      limit: int = 250) -> list[dict]:
        out, page = [], 1
        while page <= max_pages:
            base = list(params.items()) if isinstance(params, dict) else list(params or [])
            data = await self.get(path, base + [("limit", limit), ("page", page)])
            items = (data.get("_embedded") or {}).get(key) or []
            out.extend(items)
            if not (data.get("_links") or {}).get("next") or not items:
                return out
            page += 1
        logging.warning("amoCRM %s: остановился на %d страницах", path, max_pages)
        return out


def _field_value(cf: dict) -> str:
    vals = [str(v.get("value")) for v in cf.get("values") or [] if v.get("value") not in (None, "")]
    return ", ".join(vals)


async def survey(api: AmoClient, funnel_name: str = "lead funnel") -> dict:
    """Что бот видит в amoCRM. Без контактов и телефонов: только структура и счётчики."""
    acc = await api.get("/account", {"with": "users_groups"})
    pipelines = await api.get_all("/leads/pipelines", "pipelines")
    fields = await api.get_all("/leads/custom_fields", "custom_fields")
    users = await api.get_all("/users", "users")
    user_name = {u["id"]: u.get("name", "") for u in users}

    funnel = next((p for p in pipelines if funnel_name in (p.get("name") or "").casefold()), None)
    out: dict = {
        "account": acc.get("name"), "subdomain": acc.get("subdomain"),
        "pipelines": [], "funnel": None, "fields": [], "tags": [], "users": sorted(user_name.values()),
    }
    for p in pipelines:
        sts = (p.get("_embedded") or {}).get("statuses") or []
        out["pipelines"].append({"id": p["id"], "name": p.get("name"), "statuses": [
            {"id": s["id"], "name": s.get("name"), "type": s.get("type")} for s in sorted(sts, key=lambda s: s.get("sort", 0))
        ]})
    if funnel is None:
        return out

    leads = await api.get_all("/leads", "leads", {"filter[pipeline_id]": funnel["id"], "with": "contacts"})
    now = time.time()
    by_status = collections.Counter(l.get("status_id") for l in leads)
    budget_n = collections.Counter(l.get("status_id") for l in leads if l.get("price"))
    budget_sum = collections.Counter()
    for l in leads:
        if l.get("price"):
            budget_sum[l.get("status_id")] += l["price"]
    tags = collections.Counter(t.get("name") for l in leads for t in (l.get("_embedded") or {}).get("tags") or [])
    filled = collections.Counter()
    samples: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for l in leads:
        for cf in l.get("custom_fields_values") or []:
            v = _field_value(cf)
            if v:
                filled[cf["field_id"]] += 1
                samples[cf["field_id"]][v[:40]] += 1
    resp = collections.Counter(user_name.get(l.get("responsible_user_id"), "?") for l in leads)

    sts = next(p for p in out["pipelines"] if p["id"] == funnel["id"])["statuses"]
    out["funnel"] = {
        "id": funnel["id"], "name": funnel.get("name"), "total": len(leads),
        "created_24h": sum(1 for l in leads if now - (l.get("created_at") or 0) < 86400),
        "created_7d": sum(1 for l in leads if now - (l.get("created_at") or 0) < 7 * 86400),
        "updated_24h": sum(1 for l in leads if now - (l.get("updated_at") or 0) < 86400),
        "responsible": resp.most_common(),
        "statuses": [{**s, "leads": by_status.get(s["id"], 0), "with_budget": budget_n.get(s["id"], 0),
                      "budget_sum": budget_sum.get(s["id"], 0)} for s in sts],
    }
    out["tags"] = tags.most_common(40)
    for f in fields:
        enums = [e.get("value") for e in f.get("enums") or []]
        out["fields"].append({
            "id": f["id"], "name": f.get("name"), "type": f.get("type"), "enums": enums[:30],
            "filled_in_funnel": filled.get(f["id"], 0),
            "top_values": samples[f["id"]].most_common(8) if f.get("type") in ("select", "multiselect", "radiobutton", "category") else [],
        })

    # Примечания (комментарии менеджера) — на 5 последних изменённых сделках воронки.
    recent = sorted(leads, key=lambda l: l.get("updated_at") or 0, reverse=True)[:5]
    notes_info = []
    for l in recent:
        notes = await api.get_all(f"/leads/{l['id']}/notes", "notes", max_pages=2)
        kinds = collections.Counter(n.get("note_type") for n in notes)
        common = [n for n in notes if n.get("note_type") == "common"]
        last = max(common, key=lambda n: n.get("created_at") or 0) if common else None
        notes_info.append({
            "lead_id": l["id"], "status": next((s["name"] for s in sts if s["id"] == l.get("status_id")), "?"),
            "notes": dict(kinds),
            "last_comment_at": dt.datetime.fromtimestamp(last["created_at"]).strftime("%d.%m.%Y %H:%M") if last else None,
            "last_comment": ((last.get("params") or {}).get("text") or "")[:160] if last else None,
        })
    out["notes_sample"] = notes_info
    out["api_calls"] = api.calls
    return out


def render_survey(s: dict) -> str:
    """Короткий отчёт в Telegram (HTML). Полный — файлом."""
    import html

    e = html.escape
    lines = [f"🔌 <b>amoCRM подключён</b>: {e(str(s.get('account')))} ({e(str(s.get('subdomain')))}). Доступ только на чтение.", ""]
    lines.append("<b>Воронки</b>: " + ", ".join(e(p["name"] or "") for p in s["pipelines"]))
    f = s.get("funnel")
    if not f:
        lines.append("❌ Воронка «Lead funnel» не найдена.")
        return "\n".join(lines)
    lines += ["", f"<b>{e(f['name'])}</b>: сделок {f['total']} · новых за 24 ч: {f['created_24h']} · за 7 дней: "
                  f"{f['created_7d']} · изменено за 24 ч: {f['updated_24h']}"]
    for st in f["statuses"]:
        b = f" · с бюджетом {st['with_budget']} на {round(st['budget_sum']):,}".replace(",", " ") if st["with_budget"] else ""
        lines.append(f"• {e(st['name'] or '')}: {st['leads']}{b}")
    lines += ["", "<b>Ответственные</b>: " + ", ".join(f"{e(n)} {c}" for n, c in f["responsible"])]
    if s["tags"]:
        lines += ["", "<b>Теги</b>: " + ", ".join(f"{e(t or '')} ({c})" for t, c in s["tags"][:20])]
    lines += ["", "<b>Поля сделок</b> (заполнено в воронке):"]
    for fd in s["fields"]:
        if not fd["filled_in_funnel"]:
            continue
        vals = ", ".join(f"{e(v)} {c}" for v, c in fd["top_values"][:6])
        lines.append(f"• {e(fd['name'] or '')}: {fd['filled_in_funnel']}" + (f" — {vals}" if vals else ""))
    empty = [fd["name"] for fd in s["fields"] if not fd["filled_in_funnel"]]
    if empty:
        lines.append("Не заполнены ни разу: " + e(", ".join(n or "" for n in empty)))
    lines += ["", "<b>Комментарии</b> (5 последних изменённых сделок):"]
    for n in s.get("notes_sample") or []:
        c = f"«{e(n['last_comment'])}» ({n['last_comment_at']})" if n["last_comment"] else "комментариев нет"
        lines.append(f"• #{n['lead_id']} [{e(n['status'])}]: {c}")
    return "\n".join(lines)
