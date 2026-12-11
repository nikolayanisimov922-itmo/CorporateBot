"""«✅ Asana: задачи» — помощник Claude по Asana для сотрудников через Telegram.

Сотрудник выбирает себя (видит только свою кнопку; руководители — все) и пишет
запрос. Claude вызывает инструменты ниже; бот выполняет их через Asana API общим
токеном (ASANA_TOKEN) и ВСЕГДА проверяет, что проект — из проектов сотрудника
(он в списке участников проекта).

Чтение — сразу. Изменения (отметить задачу, создать задачу, поменять срок,
комментарий, отчёт в «Обзоре») Claude только ГОТОВИТ; выполняются они после
кнопки «✅ Подтвердить». К каждому изменению дописывается «через бота по запросу
<имя>», чтобы в Asana было видно, кто это сделал. Удаления и архива нет.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from dataclasses import dataclass, field

from app.asana_client import AsanaClient, AsanaError
from app.digest_common import project_number

STATUS = {"on_track": "В графике", "at_risk": "Под угрозой", "off_track": "Отстаёт",
          "on_hold": "Приостановлен", "complete": "Завершён"}
STATUS_EN = {"on_track": "On track", "at_risk": "At risk", "off_track": "Off track",
             "on_hold": "On hold", "complete": "Complete"}


def detect_lang(text: str) -> str:
    """«en», если в тексте латиницы больше, чем кириллицы."""
    cyr = len(re.findall(r"[а-яёА-ЯЁ]", text or ""))
    lat = len(re.findall(r"[a-zA-Z]", text or ""))
    return "en" if lat > cyr else "ru"


WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


@dataclass(frozen=True)
class Person:
    key: str
    name: str  # как показываем в боте
    tg_id: int | None
    asana_gid: str | None = None
    asana_name: str = ""  # как ищем в Asana, если gid неизвестен
    email: str = ""  # почта в профиле Asana — самый надёжный способ найти человека

    @property
    def name_en(self) -> str:
        return NAMES_EN.get(self.key, self.name)

    @property
    def label(self) -> str:
        """Кнопка: «Владимир / Vladimir» (для May — просто May)."""
        return self.name if self.name == self.name_en else f"{self.name} / {self.name_en}"

    @property
    def gen(self) -> str:
        """Имя в родительном падеже: «по запросу Владимира», «проекты Полины»."""
        return NAMES_GEN.get(self.key, self.name)


PEOPLE = [
    Person("ansiya", "Ансия", 8994305053, asana_name="Ansiya", email="yerimbetova.a@ivanogienko.work"),
    Person("alena", "Алена", 778023971, "1208244167441892", "Alena Lykova", email="lykova.a@ivanogienko.work"),
    Person("alina", "Алина", 424600546, asana_name="Alina Mariasova", email="mariasova.a@ivanogienko.work"),
    Person("ayana", "Аяна", 955091319, asana_name="Ayana Mukanova", email="mukanova.a@ivanogienko.work"),
    Person("eva", "Ева", 237635470, asana_name="Eva Muhitdinova", email="muhitdinova.e@ivanogienko.work"),
    Person("ilya", "Илья", 1407517553, asana_name="Ilia Sveshnikov", email="sveshnikov.i@ivanogienko.work"),
    Person("may", "May", 5273237456, asana_name="May Magdy", email="magdy.m@ivanogienko.work"),
    Person("meerim", "Меерим", 439523912, asana_name="Meerim", email="paizidin.m@ivanogienko.work"),
    Person("mohammed", "Мохамед", 6370846393, "1213805016779162", "Mohammed Baroudi", email="baroudi.m@ivanogienko.work"),
    Person("omar", "Омар", 7744946171, asana_name="Omar Alrawi", email="alrawi.o@ivanogienko.work"),
    Person("polina", "Полина", 465909302, asana_name="Polina Zhikhareva", email="zhikhareva.p@ivanogienko.work"),
    Person("tatiana", "Татьяна", 678564142, "1213526104882513", "Tatiana Bachynska", email="bachynska.t@ivanogienko.work"),
    Person("vladimir", "Владимир", 744858245, "1213804681118398", "Vladimir Belkanov", email="belkanov.v@ivanogienko.work"),
]
NAMES_EN = {'ansiya': 'Ansiya', 'alena': 'Alena', 'alina': 'Alina', 'ayana': 'Ayana', 'eva': 'Eva', 'ilya': 'Ilya', 'may': 'May', 'meerim': 'Meerim', 'mohammed': 'Mohammed', 'omar': 'Omar', 'polina': 'Polina', 'tatiana': 'Tatiana', 'vladimir': 'Vladimir'}
NAMES_GEN = {'ansiya': 'Ансии', 'alena': 'Алены', 'alina': 'Алины', 'ayana': 'Аяны', 'eva': 'Евы', 'ilya': 'Ильи', 'may': 'May', 'meerim': 'Меерим', 'mohammed': 'Мохамеда', 'omar': 'Омара', 'polina': 'Полины', 'tatiana': 'Татьяны', 'vladimir': 'Владимира'}
BY_KEY = {p.key: p for p in PEOPLE}
BY_TG = {p.tg_id: p for p in PEOPLE if p.tg_id}
# Руководители видят все кнопки и могут работать за любого (плюс админ бота).
MANAGERS = {388030123, 578077332}

PROJECT_FIELDS = ("name,members.gid,members.name,owner.name,due_on,created_at,"
                  "current_status_update.status_type,current_status_update.created_at")
TASK_FIELDS = ("name,completed,completed_at,due_on,modified_at,created_at,assignee.name,assignee.gid,"
               "memberships.section.name,memberships.project.gid")


# --- кэш (чтобы не дёргать Asana на каждый вопрос) ------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float):
    v = _cache.get(key)
    return v[1] if v and time.time() - v[0] < ttl else None


def _put(key: str, value):
    _cache[key] = (time.time(), value)
    return value


def drop_cache(prefix: str = "") -> None:
    for k in [k for k in _cache if k.startswith(prefix)]:
        del _cache[k]


async def users(api: AsanaClient, ws: str) -> list[dict]:
    return _cached("users", 3600) or _put(
        "users", await api.get_all("/users", {"workspace": ws, "opt_fields": "name,email"}))


async def resolve_person(api: AsanaClient, ws: str, p: Person) -> dict | None:
    """Пользователь Asana сотрудника: {gid, name} или None."""
    us = await users(api, ws)
    if p.email:
        hit = next((u for u in us if (u.get("email") or "").casefold() == p.email.casefold()), None)
        if hit:
            return hit
    if p.asana_gid:
        # Номер из ссылки на профиль может не совпадать с номером пользователя в API —
        # тогда ищем по имени.
        hit = next((u for u in us if u["gid"] == p.asana_gid), None)
        if hit:
            return hit
    words = p.asana_name.casefold().split()
    hits = [u for u in us if all(w in (u.get("name") or "").casefold() for w in words)]
    return hits[0] if len(hits) == 1 else None


async def project_members(api: AsanaClient, p: dict) -> list[dict]:
    """Участники проекта: из поля members, а если его нет — через /memberships."""
    if p.get("members"):
        return p["members"]
    cached = _cached(f"members:{p['gid']}", 600)
    if cached is not None:
        return cached
    ms = await api.get_all("/memberships", {"parent": p["gid"], "opt_fields": "member.gid,member.name"})
    return _put(f"members:{p['gid']}", [m.get("member") or {} for m in ms])


def is_member(members: list[dict], user: dict) -> bool:
    name = (user.get("name") or "").casefold()
    return any(m.get("gid") == user.get("gid") or (name and (m.get("name") or "").casefold() == name)
               for m in members)


async def all_projects(api: AsanaClient, ws: str) -> list[dict]:
    return _cached("projects", 300) or _put(
        "projects", await api.get_all("/projects", {"workspace": ws, "archived": "false", "opt_fields": PROJECT_FIELDS}))


async def project_tasks(api: AsanaClient, gid: str) -> list[dict]:
    return _cached(f"tasks:{gid}", 120) or _put(
        f"tasks:{gid}", await api.get_all("/tasks", {"project": gid, "opt_fields": TASK_FIELDS}))


# --- сессия сотрудника -----------------------------------------------------------------------

@dataclass
class Pending:
    kind: str
    args: dict
    text: str  # что увидит сотрудник перед подтверждением


@dataclass
class Session:
    person: Person
    user: dict  # пользователь Asana
    ws: str
    token: str
    today: dt.date
    pending: list[Pending] = field(default_factory=list)
    lang: str = "ru"  # язык последнего сообщения сотрудника — им же пишем действия и подписи

    def L(self, ru: str, en: str) -> str:
        return en if self.lang == "en" else ru

    # ---- проекты сотрудника ----
    async def scope(self, api: AsanaClient) -> list[dict]:
        projs = await all_projects(api, self.ws)
        members = await asyncio.gather(*[project_members(api, p) for p in projs])
        return [p for p, ms in zip(projs, members) if is_member(ms, self.user)]

    async def find_project(self, api: AsanaClient, ref: str) -> dict:
        ref = str(ref or "").strip()
        mine = await self.scope(api)
        hits = [p for p in mine if p["gid"] == ref]
        if not hits and ref:
            r = ref.upper()  # «385» → 385-02, 385-03…; «385-02» → точно; «238» → 238/242-04
            hits = [p for p in mine if (project_number(p["name"]) or "").upper().startswith(r)]
        if not hits:
            hits = [p for p in mine if ref.casefold() in p["name"].casefold()]
        if not hits:
            raise ValueError(f"Project «{ref}» is not among {self.person.name_en}'s projects (only projects where they are a member). / "
                             f"Проект «{ref}» не найден среди проектов {self.person.gen}. "
                             "Работать можно только с проектами, где сотрудник — участник.")
        if len(hits) > 1:
            exact = [p for p in hits if (project_number(p["name"]) or "").upper() == ref.upper()]
            if len(exact) == 1:
                return exact[0]
            raise ValueError("Подходит несколько проектов: " + "; ".join(p["name"] for p in hits[:8])
                             + ". Уточните номер.")
        return hits[0]

    async def check_task(self, api: AsanaClient, task_gid: str) -> dict:
        t = await api.get_one(f"/tasks/{task_gid}", {
            "opt_fields": "name,completed,due_on,assignee.name,memberships.project.gid,memberships.project.name"})
        mine = {p["gid"] for p in await self.scope(api)}
        projs = [m.get("project") or {} for m in t.get("memberships") or []]
        if not any(p.get("gid") in mine for p in projs):
            raise ValueError("Эта задача не из проектов сотрудника — менять её нельзя.")
        t["_project"] = next(p.get("name", "") for p in projs if p.get("gid") in mine)
        return t

    # ---- инструменты для Claude ----
    async def run(self, name: str, args: dict) -> dict:
        async with AsanaClient(self.token) as api:
            fn = getattr(self, f"t_{name}", None)
            if fn is None:
                raise ValueError(f"нет инструмента {name}")
            return await fn(api, **(args or {}))

    async def t_list_my_projects(self, api) -> dict:
        mine = await self.scope(api)
        tasks = await asyncio.gather(*[project_tasks(api, p["gid"]) for p in mine])
        out = []
        for p, ts in zip(mine, tasks):
            open_ = [t for t in ts if not t.get("completed")]
            done = [t["completed_at"] for t in ts if t.get("completed_at")]
            su = p.get("current_status_update") or {}
            out.append({
                "id": p["gid"], "name": p["name"], "owner": (p.get("owner") or {}).get("name"),
                "due_on": p.get("due_on"), "created_at": (p.get("created_at") or "")[:10],
                "status": STATUS.get(su.get("status_type"), "нет отчёта"),
                "last_report": (su.get("created_at") or "")[:10] or None,
                "tasks_total": len(ts), "open": len(open_),
                "overdue": sum(1 for t in open_ if t.get("due_on") and t["due_on"] < self.today.isoformat()),
                "my_open": sum(1 for t in open_ if (t.get("assignee") or {}).get("gid") == self.user["gid"]),
                "last_completed": max(done)[:10] if done else None,
                "last_change": max((t.get("modified_at") or "" for t in ts), default="")[:10] or None,
            })
        return {"employee": self.person.name, "today": self.today.isoformat(), "projects": out}

    async def t_get_project(self, api, project: str) -> dict:
        p = await self.find_project(api, project)
        ts = await project_tasks(api, p["gid"])
        ups = await api.get_all("/status_updates", {
            "parent": p["gid"], "opt_fields": "status_type,title,text,created_at,author.name"})
        sections: dict[str, list] = {}
        for t in ts:
            sec = next(((m.get("section") or {}).get("name") for m in t.get("memberships") or []
                        if (m.get("project") or {}).get("gid") == p["gid"]), "") or "Без раздела"
            sections.setdefault(sec, []).append({
                "id": t["gid"], "name": t.get("name"), "done": bool(t.get("completed")),
                "due_on": t.get("due_on"), "assignee": (t.get("assignee") or {}).get("name"),
                "completed_at": (t.get("completed_at") or "")[:10] or None,
            })
        ups = sorted(ups, key=lambda u: u.get("created_at") or "")[-3:]
        return {
            "id": p["gid"], "name": p["name"], "owner": (p.get("owner") or {}).get("name"),
            "due_on": p.get("due_on"),
            "sections": [{"section": k, "tasks": v} for k, v in sections.items()],
            "recent_reports": [{"date": (u.get("created_at") or "")[:10], "author": (u.get("author") or {}).get("name"),
                                "status": STATUS.get(u.get("status_type"), u.get("status_type")),
                                "title": u.get("title"), "text": (u.get("text") or "")[:1500]} for u in ups],
        }

    async def t_find_tasks(self, api, text: str = "", project: str | None = None,
                           only_open: bool = True, assigned_to_me: bool = False) -> dict:
        projs = [await self.find_project(api, project)] if project else await self.scope(api)
        tasks = await asyncio.gather(*[project_tasks(api, p["gid"]) for p in projs])
        q, out = (text or "").casefold(), []
        for p, ts in zip(projs, tasks):
            for t in ts:
                if only_open and t.get("completed"):
                    continue
                if assigned_to_me and (t.get("assignee") or {}).get("gid") != self.user["gid"]:
                    continue
                if q and q not in (t.get("name") or "").casefold():
                    continue
                out.append({"id": t["gid"], "name": t.get("name"), "project": p["name"],
                            "done": bool(t.get("completed")), "due_on": t.get("due_on"),
                            "assignee": (t.get("assignee") or {}).get("name")})
        return {"found": len(out), "tasks": out[:80]}

    async def t_find_user(self, api, name: str) -> dict:
        q = name.casefold()
        hits = [u for u in await users(api, self.ws) if q in (u.get("name") or "").casefold()
                or q in (u.get("email") or "").casefold()]
        return {"users": [{"id": u["gid"], "name": u.get("name")} for u in hits[:10]]}

    # ---- изменения: только подготовка, выполнение — после кнопки ----
    def _propose(self, kind: str, args: dict, text: str) -> dict:
        self.pending.append(Pending(kind, args, text))
        return {"prepared": text, "note": "Ждёт подтверждения кнопкой «✅ Подтвердить». Пока НЕ выполнено."}

    async def t_complete_task(self, api, task_id: str) -> dict:
        t = await self.check_task(api, task_id)
        if t.get("completed"):
            return {"info": f"Задача «{t['name']}» уже отмечена выполненной."}
        return self._propose("complete", {"task": task_id}, self.L(f"Отметить выполненной: «{t['name']}» ({t['_project']})",
                                                                     f"Mark complete: «{t['name']}» ({t['_project']})"))

    async def t_set_due_date(self, api, task_id: str, due_on: str) -> dict:
        dt.date.fromisoformat(due_on)
        t = await self.check_task(api, task_id)
        return self._propose("due", {"task": task_id, "due_on": due_on},
                             self.L(f"Срок задачи «{t['name']}» ({t['_project']}): {t.get('due_on') or 'нет'} → {due_on}",
                                    f"Due date of «{t['name']}» ({t['_project']}): {t.get('due_on') or 'none'} → {due_on}"))

    async def t_add_comment(self, api, task_id: str, text: str) -> dict:
        t = await self.check_task(api, task_id)
        return self._propose("comment", {"task": task_id, "text": text},
                             self.L(f"Комментарий к «{t['name']}» ({t['_project']}): {text}",
                                    f"Comment on «{t['name']}» ({t['_project']}): {text}"))

    async def t_create_task(self, api, project: str, name: str, assignee_id: str | None = None,
                            due_on: str | None = None, section: str | None = None, notes: str | None = None) -> dict:
        p = await self.find_project(api, project)
        if due_on:
            dt.date.fromisoformat(due_on)
        who = None
        if assignee_id:
            who = next((u for u in await users(api, self.ws) if u["gid"] == assignee_id), None)
            if who is None:
                raise ValueError("Исполнитель не найден — сначала найдите его через find_user.")
        sec_gid = None
        if section:
            secs = await api.get_all(f"/projects/{p['gid']}/sections", {"opt_fields": "name"})
            sec_gid = next((s["gid"] for s in secs if section.casefold() in (s.get("name") or "").casefold()), None)
            if sec_gid is None:
                raise ValueError(f"Раздел «{section}» не найден. Есть: " + "; ".join(s.get("name", "") for s in secs))
        desc = (self.L(f"Создать задачу «{name}» в {p['name']}", f"Create task «{name}» in {p['name']}")
                + (self.L(f", раздел «{section}»", f", section «{section}»") if section else "")
                + (self.L(f", исполнитель {who['name']}", f", assignee {who['name']}") if who else "")
                + (self.L(f", срок {due_on}", f", due {due_on}") if due_on else ""))
        return self._propose("create", {"project": p["gid"], "name": name, "assignee": assignee_id,
                                        "due_on": due_on, "section": sec_gid, "notes": notes or ""}, desc)

    async def t_create_status_report(self, api, project: str, status: str, title: str = "",
                                     summary: str = "", done: str = "", blockers: str = "",
                                     next_steps: str = "") -> dict:
        p = await self.find_project(api, project)
        missing = [n for n, v in (("статус", status in STATUS), ("краткое резюме", summary.strip()),
                                  ("что сделано", done.strip()), ("что мешает / риски (можно «нет»)", blockers.strip()),
                                  ("дальнейшие действия", next_steps.strip())) if not v]
        if missing:
            return {"error": "Отчёт не по формату — не хватает: " + ", ".join(missing)
                    + ". Спросите сотрудника, отчёт пока не готовим."}
        title = title.strip() or self.L(f"Отчёт {self.today:%d.%m.%Y}", f"Status update {self.today:%d.%m.%Y}")
        if self.lang == "en":
            text = (f"Summary: {summary.strip()}\n\nWhat we've accomplished:\n{done.strip()}\n\n"
                    f"Blockers / risks:\n{blockers.strip()}\n\nNext steps:\n{next_steps.strip()}")
            return self._propose("report", {"project": p["gid"], "status": status, "title": title, "text": text},
                                 f"Status update in {p['name']} — {STATUS_EN[status]}, «{title}»:\n{text}")
        text = (f"Кратко: {summary.strip()}\n\nЧто сделано:\n{done.strip()}\n\n"
                f"Что мешает / риски:\n{blockers.strip()}\n\nДальнейшие действия:\n{next_steps.strip()}")
        return self._propose("report", {"project": p["gid"], "status": status, "title": title, "text": text},
                             f"Отчёт в «Обзоре» {p['name']} — {STATUS[status]}, «{title}»:\n{text}")

    # ---- выполнение после «✅ Подтвердить» ----
    async def execute(self) -> list[str]:
        sign = self.L(f"через Telegram-бота по запросу {self.person.gen}",
                      f"via Telegram bot on behalf of {self.person.name_en}")
        via = self.L("через Telegram-бота", "via Telegram bot")
        who = self.L(self.person.name, self.person.name_en)
        done = []
        async with AsanaClient(self.token) as api:
            for a in self.pending:
                try:
                    if a.kind in ("complete", "due", "comment"):
                        await self.check_task(api, a.args["task"])  # ещё раз — вдруг состав проекта изменился
                    else:
                        await self.find_project(api, a.args["project"])
                    if a.kind == "complete":
                        await api.write("PUT", f"/tasks/{a.args['task']}", {"completed": True})
                        await api.write("POST", f"/tasks/{a.args['task']}/stories", {"text": self.L(f"✅ Отмечено {sign}", f"✅ Completed {sign}")})
                    elif a.kind == "due":
                        await api.write("PUT", f"/tasks/{a.args['task']}", {"due_on": a.args["due_on"]})
                        await api.write("POST", f"/tasks/{a.args['task']}/stories",
                                        {"text": self.L(f"📅 Срок изменён на {a.args['due_on']} {sign}",
                                                        f"📅 Due date changed to {a.args['due_on']} {sign}")})
                    elif a.kind == "comment":
                        await api.write("POST", f"/tasks/{a.args['task']}/stories",
                                        {"text": f"{a.args['text']}\n\n— {who} ({via})"})
                    elif a.kind == "create":
                        data = {"name": a.args["name"],
                                "notes": (a.args["notes"] + "\n\n" if a.args["notes"] else "") + self.L(f"Создано {sign}", f"Created {sign}")}
                        if a.args["section"]:
                            data["memberships"] = [{"project": a.args["project"], "section": a.args["section"]}]
                        else:
                            data["projects"] = [a.args["project"]]
                        if a.args["assignee"]:
                            data["assignee"] = a.args["assignee"]
                        if a.args["due_on"]:
                            data["due_on"] = a.args["due_on"]
                        await api.write("POST", "/tasks", data)
                    elif a.kind == "report":
                        await api.write("POST", "/status_updates", {
                            "parent": a.args["project"], "status_type": a.args["status"],
                            "title": a.args["title"], "text": a.args["text"] + f"\n\n— {who}, {via}",
                        })
                    done.append(f"✅ {a.text.splitlines()[0]}")
                except (AsanaError, ValueError) as err:
                    done.append(f"❌ {a.text.splitlines()[0]} — {self.L('не выполнено', 'not done')}: {err}")
        self.pending.clear()
        drop_cache("tasks:")
        drop_cache("projects")
        return done

    def system_prompt(self) -> str:
        return (
            f"Ты помощник по Asana в компании IO Design. Сейчас ты работаешь для сотрудника: "
            f"{self.person.name} (в Asana — {self.user.get('name')}). "
            f"Сегодня {self.today:%d.%m.%Y}, {WEEKDAYS[self.today.weekday()]} (время Дубая).\n"
            "Правила:\n"
            "- Работай ТОЛЬКО с проектами этого сотрудника (где он участник). Инструменты уже "
            "ограничены этими проектами; о чужих проектах не рассказывай.\n"
            "- Сводки, списки, поиск — делай сразу. Для сводок по проектам начинай с "
            "list_my_projects; детали проекта — get_project.\n"
            "- Изменения (отметить задачу, создать задачу, поменять срок, комментарий, отчёт) "
            "ты только ГОТОВИШЬ инструментами — их выполнит сотрудник кнопкой «✅ Подтвердить». "
            "Никогда не пиши, что уже сделано: пиши «подготовил, подтвердите кнопкой ниже».\n"
            "- Перед изменением найди точную задачу (get_project / find_tasks). Если подходит "
            "несколько — спроси, какую именно. Исполнителя ищи через find_user.\n"
            "- Даты — в формате ГГГГ-ММ-ДД; «на пятницу» и т.п. считай от сегодняшней даты.\n"
            "- Отчёт в «Обзоре» — строго по формату: статус (В графике / Под угрозой / Отстаёт / "
            "Приостановлен / Завершён), краткое резюме, что сделано, что мешает / риски (можно "
            "«нет»), дальнейшие действия. Посмотри прошлые отчёты проекта (get_project) и держи "
            "их стиль. Если чего-то не хватает — спроси сотрудника, подскажи, что нужно "
            "дописать, и только потом готовь отчёт.\n"
            "- Будь подсказчиком: если запрос неполный или задачу лучше сформулировать иначе — "
            "скажи об этом коротко.\n"
            "- Удалять задачи и архивировать проекты нельзя — так и отвечай.\n"
            "- ЯЗЫК: отвечай на том языке, на котором пишет сотрудник (русский или английский). "
            "Английские запросы понимай и выполняй так же, как русские. Отчёт пиши на языке сотрудника.\n"
            "- Отвечай кратко. Проекты называй номером и коротким адресом. "
            "Списки — строками с «•», жирный — **так**, без заголовков #."
        )


TOOLS = [
    {"name": "list_my_projects",
     "description": "Все проекты сотрудника (где он участник): статус, плановая дата, задачи всего/открыто/просрочено/"
                    "на нём, дата последней отметки задачи и последнего изменения.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_project",
     "description": "Детали проекта сотрудника: разделы (этапы) с задачами (id, выполнена, срок, исполнитель) "
                    "и последние 3 отчёта из «Обзора». project — номер (например 385-02 или 385), название или id.",
     "input_schema": {"type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}},
    {"name": "find_tasks",
     "description": "Поиск задач по проектам сотрудника: text — часть названия; project — ограничить проектом; "
                    "only_open — только открытые (по умолчанию да); assigned_to_me — только задачи на сотруднике.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string"}, "project": {"type": "string"},
         "only_open": {"type": "boolean"}, "assigned_to_me": {"type": "boolean"}}}},
    {"name": "find_user",
     "description": "Найти пользователя Asana по имени или почте (для исполнителя новой задачи).",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "complete_task",
     "description": "ПОДГОТОВИТЬ отметку задачи выполненной (выполнится после подтверждения).",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "set_due_date",
     "description": "ПОДГОТОВИТЬ изменение срока задачи. due_on — ГГГГ-ММ-ДД.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "due_on": {"type": "string"}},
                      "required": ["task_id", "due_on"]}},
    {"name": "add_comment",
     "description": "ПОДГОТОВИТЬ комментарий к задаче.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "text": {"type": "string"}},
                      "required": ["task_id", "text"]}},
    {"name": "create_task",
     "description": "ПОДГОТОВИТЬ новую задачу в проекте сотрудника. assignee_id — из find_user; due_on — ГГГГ-ММ-ДД; "
                    "section — название раздела (этапа), если нужно.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string"}, "name": {"type": "string"}, "assignee_id": {"type": "string"},
         "due_on": {"type": "string"}, "section": {"type": "string"}, "notes": {"type": "string"}},
         "required": ["project", "name"]}},
    {"name": "create_status_report",
     "description": "ПОДГОТОВИТЬ отчёт в «Обзоре» проекта. status: on_track (В графике), at_risk (Под угрозой), "
                    "off_track (Отстаёт), on_hold (Приостановлен), complete (Завершён). Все поля обязательны: "
                    "summary — краткое резюме, done — что сделано, blockers — что мешает/риски (можно «нет»), "
                    "next_steps — дальнейшие действия. Если чего-то нет — сначала спроси сотрудника.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string"}, "status": {"type": "string", "enum": list(STATUS)},
         "title": {"type": "string"}, "summary": {"type": "string"}, "done": {"type": "string"},
         "blockers": {"type": "string"}, "next_steps": {"type": "string"}},
         "required": ["project", "status", "summary", "done", "blockers", "next_steps"]}},
]
