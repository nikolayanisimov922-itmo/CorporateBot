"""Утренний дайджест → блок Asana: сбор данных (только чтение) и пункты для получателя.

Сбор (collect) — один раз на отправку, общий для получателей этого времени.
Пункты (render) — для каждого получателя по его «снимку» и окну (с его прошлого
дайджеста): требуют внимания, изменения, новые проекты, подходит срок, проекты не
ведутся; Николаю ещё «без изменений за сутки» и «проблемы в проектах».

Действие человека — запись истории задачи с заполненным created_by или отчёт в
«Обзоре» с автором. Автоматика (правила Asana, ночные пересчёты) не считается.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from app.asana_client import AsanaClient
from app.digest_common import (
    days_word,
    e,
    first_name,
    fmt_ddmm,
    project_number,
    project_type,
    sort_key,
    title,
    working_days_between,
)

STATUS_RU = {
    "on_track": "В графике",
    "at_risk": "Под угрозой",
    "off_track": "Отстаёт",
    "on_hold": "Приостановлен",
    "complete": "Завершён",
    "achieved": "Завершён",
    "partial": "Завершён частично",
    "missed": "Не выполнен",
    "dropped": "Отменён",
}
ATTENTION = {"at_risk", "off_track", "on_hold"}
DONE = {"complete", "achieved", "partial", "missed", "dropped"}
WILL_RE = re.compile(r"будет\s+(комплектаци|стройк)", re.IGNORECASE)
HEADER_RE = re.compile(r"^\s*-{2,}\s*(DESIGN|PROCUREMENT|CONSTRUCTION)\s*-{2,}\s*$", re.IGNORECASE)
BLOCK_RU = {"DESIGN": ("Дизайн", "завершён"), "PROCUREMENT": ("Комплектация", "завершена"),
            "CONSTRUCTION": ("Стройка", "завершена")}
NEXT_RU = {"PROCUREMENT": "комплектация", "CONSTRUCTION": "стройка"}
DEADLINES = (14, 7, 3)
NOT_MAINTAINED_WD = 3
FIRST_SCAN = dt.timedelta(days=21)

PROJECT_FIELDS = ",".join([
    "name", "owner.name", "members.name", "due_on", "created_at", "archived",
    "current_status_update.status_type", "current_status_update.text",
    "current_status_update.created_at", "current_status_update.author.name",
])
TASK_FIELDS = "name,completed,completed_at,due_on,modified_at,memberships.section.gid,memberships.project.gid"


def _ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Task:
    gid: str
    name: str
    completed: bool
    completed_at: dt.datetime | None
    due_on: str | None
    section: str | None


@dataclass
class Update:
    gid: str
    status: str
    text: str
    author: str
    created_at: dt.datetime


@dataclass
class Project:
    gid: str
    name: str
    number: str
    owner: str
    members: list[str]
    due_on: str | None
    created_at: dt.datetime | None
    status: str | None
    status_gid: str | None
    status_text: str
    status_at: dt.datetime | None
    sections: list[tuple[str, str]] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    human: list[dt.datetime] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.status not in DONE

    @property
    def plan_date(self) -> str | None:
        """Плановая дата: дата окончания проекта, иначе самый поздний срок открытых задач."""
        if self.due_on:
            return self.due_on
        dues = [t.due_on for t in self.tasks if not t.completed and t.due_on]
        return max(dues) if dues else None

    @property
    def stage(self) -> str:
        """«дизайн» / «реализация» — НЕ по коду номера, а по самому проекту.

        Новая структура: раздел DESIGN закрыт полностью → реализация, иначе дизайн
        (нет блока DESIGN, но есть PROCUREMENT/CONSTRUCTION → реализация).
        Старая структура: закрыта «Будет комплектация / стройка» → реализация, иначе дизайн.
        """
        blocks = self.blocks()
        if blocks:
            design = next((ts for b, ts in blocks if b == "DESIGN"), None)
            if design is None:
                return "реализация"
            return "реализация" if design and all(t.completed for t in design) else "дизайн"
        return "реализация" if any(t.completed and WILL_RE.search(t.name) for t in self.tasks) else "дизайн"

    def blocks(self) -> list[tuple[str, list[Task]]]:
        """Новая структура: [(DESIGN|PROCUREMENT|CONSTRUCTION, задачи блока)]."""
        out: list[tuple[str, set[str]]] = []
        for gid, name in self.sections:
            m = HEADER_RE.match(name or "")
            if m:
                out.append((m.group(1).upper(), {gid}))
            elif out and "regular tasks" not in (name or "").lower():
                out[-1][1].add(gid)
        return [
            (b, [t for t in self.tasks if t.section in secs and not WILL_RE.search(t.name)])
            for b, secs in out
        ]


@dataclass
class AsanaData:
    projects: list[Project]
    archived: dict[str, str]  # gid → название (клиентские архивные)
    last_action: dict[str, str]  # gid → ISO время последнего действия человека
    scanned_from: dt.datetime


async def collect(token: str, workspace: str, scan_from: dt.datetime, state: dict) -> AsanaData:
    """Читает Asana. state — общее хранилище: last_scan, last_action (обновляется здесь)."""
    last_scan = _ts(state.get("last_scan"))
    now = dt.datetime.now(dt.timezone.utc)
    horizon = min(scan_from, last_scan) if last_scan else min(scan_from, now - FIRST_SCAN)
    async with AsanaClient(token) as api:
        raw = await api.get_all("/projects", {"workspace": workspace, "archived": "false", "opt_fields": PROJECT_FIELDS})
        arch = await api.get_all("/projects", {"workspace": workspace, "archived": "true", "opt_fields": "name"})
        projects = []
        for p in raw:
            num = project_number(p.get("name", ""))
            if not num:
                continue
            su = p.get("current_status_update") or {}
            projects.append(Project(
                gid=p["gid"], name=p.get("name", ""), number=num,
                owner=((p.get("owner") or {}).get("name") or ""),
                members=[m.get("name", "") for m in p.get("members") or []],
                due_on=p.get("due_on"), created_at=_ts(p.get("created_at")),
                status=su.get("status_type"), status_gid=su.get("gid"),
                status_text=su.get("text") or "", status_at=_ts(su.get("created_at")),
            ))

        async def load(pr: Project) -> None:
            secs, tasks, ups = await asyncio.gather(
                api.get_all(f"/projects/{pr.gid}/sections", {"opt_fields": "name"}),
                api.get_all("/tasks", {"project": pr.gid, "opt_fields": TASK_FIELDS}),
                api.get_all("/status_updates", {
                    "parent": pr.gid, "created_since": horizon.isoformat(),
                    "opt_fields": "status_type,text,created_at,author.name",
                }),
            )
            pr.sections = [(s["gid"], s.get("name", "")) for s in secs]
            changed = []
            for t in tasks:
                sec = next((m.get("section", {}).get("gid") for m in t.get("memberships") or []
                            if (m.get("project") or {}).get("gid") == pr.gid), None)
                pr.tasks.append(Task(t["gid"], t.get("name", ""), bool(t.get("completed")),
                                     _ts(t.get("completed_at")), t.get("due_on"), sec))
                mod = _ts(t.get("modified_at"))
                if mod and mod >= horizon:
                    changed.append(t["gid"])
            for u in ups:
                at = _ts(u.get("created_at"))
                if not at:
                    continue
                author = (u.get("author") or {}).get("name") or ""
                pr.updates.append(Update(u["gid"], u.get("status_type") or "", u.get("text") or "", author, at))
                if author:
                    pr.human.append(at)
            stories = await asyncio.gather(*[
                api.get_all(f"/tasks/{g}/stories", {"opt_fields": "created_at,created_by.name,resource_subtype"})
                for g in changed
            ])
            for lst in stories:
                for s in lst:
                    at = _ts(s.get("created_at"))
                    if at and at >= horizon and (s.get("created_by") or {}).get("gid"):
                        pr.human.append(at)

        await asyncio.gather(*[load(p) for p in projects])
        logging.info("Дайджест/Asana: проектов %d, запросов %d", len(projects), api.calls)

    last_action = dict(state.get("last_action") or {})
    for p in projects:
        if p.human:
            newest = max(p.human).isoformat()
            if newest > last_action.get(p.gid, ""):
                last_action[p.gid] = newest
    state["last_action"] = last_action
    state["last_scan"] = now.isoformat()
    archived = {a["gid"]: a.get("name", "") for a in arch if project_number(a.get("name", ""))}
    return AsanaData(projects, archived, last_action, horizon)


# --- пункты для получателя --------------------------------------------------------------

Summarize = Callable[[str, str], Awaitable[str]]  # (gid отчёта, текст) → 1–2 строки


@dataclass
class AsanaView:
    sections: list[tuple[str, list[str]]]  # [(заголовок HTML, строки HTML)]
    snapshot: dict
    plain: str  # текстом — для «Наблюдений»


async def render(
    data: AsanaData,
    snap: dict | None,
    window_start: dt.datetime,
    today: dt.date,
    summarize: Summarize,
    us_first: bool,
    nikolay: bool,
) -> AsanaView:
    first_run = snap is None
    old: dict = (snap or {}).get("projects", {})
    new_snap: dict = {"projects": {}}

    def key(p: Project):
        return sort_key(p.number, us_first, p.name)

    projects = sorted(data.projects, key=key)
    attention, changes, new_projects, not_maintained, quiet, problems = [], [], [], [], [], []
    deadlines: dict[int, list[str]] = {d: [] for d in DEADLINES}
    nm_gids = set()

    for p in projects:
        o = old.get(p.gid)
        st = f" ({p.stage})"
        t = e(title(p.number, p.name)) + st
        owner = first_name(p.owner) or "нет ответственного"
        will_done = bool((o or {}).get("will_done"))
        blocks_now = {b for b, ts in p.blocks() if ts and all(x.completed for x in ts)}
        warned = set((o or {}).get("warned", []))
        in_window = [h for h in p.human if h >= window_start]

        # 1. Требуют внимания
        if p.status in ATTENTION:
            line = (f"• {t} — {STATUS_RU.get(p.status, p.status)} "
                    f"(отчёт {fmt_ddmm(p.status_at.date() if p.status_at else None)}) — {e(owner)}")
            if p.status_text.strip() and p.status_gid:
                line += "\n  " + e(await summarize(p.status_gid, p.status_text))
            attention.append(line)

        # 2. Изменения (только если проект уже был в снимке — иначе это первый взгляд)
        ev: list[tuple[int, str]] = []
        if o is not None:
            will = [x for x in p.tasks if x.completed and x.completed_at and x.completed_at >= window_start
                    and WILL_RE.search(x.name)]
            if will and not will_done:
                text = " ".join(x.name.lower() for x in will)
                komp, build = "комплектаци" in text, "стройк" in text
                if (komp and build) or (komp and p.number.endswith("4")):
                    what = "комплектацию и стройку"
                else:
                    what = "комплектацию" if komp else "стройку"
                ev.append((1, f"проект заходит в {what}"))
            for b, ts in p.blocks():
                if b in blocks_now and b not in set(o.get("blocks_done", [])):
                    name, verb = BLOCK_RU[b]
                    order = [x for x, _ in p.blocks()]
                    nxt = next((x for x in order[order.index(b) + 1:]), None)
                    contract = p.number[-1] in "34" or will_done or bool(will)
                    if nxt and contract:
                        ev.append((2, f"{name} {verb} ({e(owner)}), впереди {NEXT_RU[nxt]}"))
                    elif b == "DESIGN" and p.number.endswith("2"):
                        ev.append((2, f"{name} {verb} — проект выполнен по дизайну"))
                    else:
                        ev.append((2, f"{name} {verb} ({e(owner)})"))
            reports = [u for u in p.updates if u.created_at >= window_start]
            for u in sorted(reports, key=lambda u: u.created_at):
                s = await summarize(u.gid, u.text) if u.text.strip() else "без текста"
                ev.append((3, f"новый отчёт ({e(first_name(u.author) or '—')}, "
                              f"{STATUS_RU.get(u.status, u.status)}): {e(s)}"))
            if not reports and o.get("status") != p.status and (o.get("status") or p.status):
                ev.append((4, f"статус: {STATUS_RU.get(o.get('status'), '—')} → {STATUS_RU.get(p.status, '—')}"))
            if o.get("due") != p.due_on:
                if o.get("due") and p.due_on:
                    ev.append((5, f"срок перенесён с {fmt_ddmm(o['due'])} на {fmt_ddmm(p.due_on)}"))
                elif p.due_on:
                    ev.append((5, f"назначен срок {fmt_ddmm(p.due_on)}"))
                else:
                    ev.append((5, "плановая дата снята"))
            if o.get("owner") != p.owner and (o.get("owner") or p.owner):
                ev.append((6, f"новый ответственный: {e(first_name(p.owner) or 'нет')} "
                              f"(был {e(first_name(o.get('owner')) or 'нет')})"))
        if ev:
            ev.sort()
            changes.append((key(p), f"• {t} — " + "; ".join(x for _, x in ev)))

        # 3. Новые проекты
        if p.created_at and p.created_at >= window_start:
            team = [first_name(m) for m in p.members if m and m != p.owner]
            line = f"• {t} — {project_type(p.number)}. Ответственный: {e(owner)}."
            if team:
                line += f" Команда: {e(', '.join(dict.fromkeys(team)))}."
            line += f" План до {fmt_ddmm(p.plan_date)}"
            new_projects.append(line)

        # 4. Подходит срок
        plan = p.plan_date
        if plan and p.active:
            left = (dt.date.fromisoformat(plan) - today).days
            hits = [d for d in DEADLINES if 0 <= left <= d and d not in warned]
            if hits:
                d = min(hits)
                deadlines[d].append(f"{t} ({fmt_ddmm(plan)})")
                warned.update(x for x in DEADLINES if x >= d)

        # 5. Не ведутся
        last = data.last_action.get(p.gid)
        if p.active and p.status != "on_hold":
            if last:
                wd = working_days_between(dt.datetime.fromisoformat(last).date(), today)
                if wd > NOT_MAINTAINED_WD:
                    not_maintained.append((p, f"{e(p.number)}{st} — {e(owner)} ({wd} дн.)"))
                    nm_gids.add(p.gid)
            else:
                not_maintained.append((p, f"{e(p.number)}{st} — {e(owner)} (3+ нед.)"))
                nm_gids.add(p.gid)

        # 6. Без изменений (Николаю)
        if nikolay and p.active and p.gid not in nm_gids and not in_window:
            quiet.append(e(p.number) + st)

        new_snap["projects"][p.gid] = {
            "number": p.number, "owner": p.owner, "due": p.due_on, "status": p.status,
            "blocks_done": sorted(blocks_now), "will_done": will_done or any(
                x.completed and WILL_RE.search(x.name) for x in p.tasks),
            "warned": sorted(warned),
        }

    # 7. Закрыт в Asana (перенесён в архив)
    for gid, name in data.archived.items():
        o = old.get(gid)
        if o is not None:
            num = project_number(name) or o.get("number", "")
            changes.append((sort_key(num, us_first, name), f"• {e(title(num, name))} — закрыт в Asana"))

    # Проблемы (Николаю)
    if nikolay:
        no_owner = [f"{p.number} ({p.stage})" for p in projects if not p.owner]
        no_due = [f"{p.number} ({p.stage})" for p in projects if p.active and not p.due_on]
        overdue = [f"{p.number} ({p.stage}, план {fmt_ddmm(p.due_on)})" for p in projects
                   if today.weekday() == 0 and p.active and p.due_on and dt.date.fromisoformat(p.due_on) < today]
        done_not_arch = [f"{p.number} ({p.stage})" for p in projects if p.status in DONE]
        for label, items in (("Нет ответственного", no_owner), ("Нет плановой даты", no_due),
                             ("Срок прошёл (по понедельникам)", overdue),
                             ("Статус «Завершён», но не в архиве", done_not_arch)):
            if items:
                problems.append(f"{label}: {e(', '.join(items))}")

    sections: list[tuple[str, list[str]]] = []
    if attention:
        sections.append(("🔴 <b>ТРЕБУЮТ ВНИМАНИЯ</b>", attention))
    if changes and not first_run:
        sections.append(("📈 <b>ИЗМЕНЕНИЯ</b>", [x for _, x in sorted(changes, key=lambda c: c[0])]))
    if new_projects:
        sections.append(("🆕 <b>НОВЫЕ ПРОЕКТЫ</b>", new_projects))
    dl = [f"До плановой даты окончания осталось {d} {days_word(d)}: " + ", ".join(items)
          for d, items in sorted(deadlines.items(), reverse=True) if items]
    if dl:
        sections.append(("⏰ <b>ПОДХОДИТ СРОК</b>", dl))
    # «Не ведутся», «без изменений», «проблемы» — только Николаю (пока команда приучается
    # вести Asana, список большой и отвлекает Александра и Ивана).
    if nikolay and (not_maintained or quiet or problems):
        sections.append(("— только для Николая —", []))
        if not_maintained:
            sections.append(("⚠️ <b>ПРОЕКТЫ НЕ ВЕДУТСЯ</b> (больше 3 рабочих дней без действий)",
                             [", ".join(x for _, x in not_maintained)]))
        if quiet:
            sections.append(("⚪ <b>БЕЗ ИЗМЕНЕНИЙ ЗА СУТКИ</b>", [", ".join(quiet)]))
        if problems:
            sections.append(("🛠 <b>ПРОБЛЕМЫ В ПРОЕКТАХ</b>", problems))
    if not sections:
        sections.append(("Событий по проектам нет.", []))
    plain = "\n".join(re.sub(r"<[^>]+>", "", h) + "\n" + "\n".join(re.sub(r"<[^>]+>", "", x) for x in ls)
                      for h, ls in sections)
    return AsanaView(sections, new_snap, plain)


def stage_map(data: AsanaData | None) -> dict[str, str]:
    """{номер проекта: стадия} — для пометок в блоках WhatsApp и мастер-таблиц."""
    out: dict[str, str] = {}
    for p in (data.projects if data else []):
        out[p.number.upper()] = p.stage
    return out


def stage_for(number: str, stages: dict[str, str]) -> str | None:
    """Стадия по номеру: точное совпадение; иначе — если у всех проектов с той же
    основой номера (393-02, 393-03…) стадия одна."""
    n = number.upper()
    if n in stages:
        return stages[n]
    base = re.split(r"-0\d$", n)[0]
    same = {v for k, v in stages.items() if re.split(r"-0\d$", k)[0] == base}
    return same.pop() if len(same) == 1 else None
