"""Asana для бота встреч (ТЗ, разделы 8, 9): статусы задач, проекты, создание задач.

Ключ — ASANA_TOKEN корпоративного бота (аккаунт Ивана). Задачи создаются только после
нажатия кнопки руководителем. Повтор при 429/5xx — только для чтения: повтор создания
задачи после 5xx мог бы создать дубль, поэтому при создании повторяем только 429.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from dataclasses import dataclass

from app.asana_assistant import all_projects, resolve_person
from app.asana_client import AsanaClient, AsanaError
from app.people import ALL_BY_KEY, Person
from meetbot.retry import ApiError, with_retries
from meetbot.textutil import project_name_number

log = logging.getLogger(__name__)

STATUS_DONE, STATUS_WORK, STATUS_LATE, STATUS_NONE, STATUS_GONE = "done", "work", "late", "none", "gone"
STATUS_ICON = {STATUS_DONE: "✅ Выполнено", STATUS_WORK: "🔄 В работе", STATUS_LATE: "⚠️ Просрочено",
               STATUS_NONE: "⚪ Без задачи", STATUS_GONE: "❔ Задача удалена"}


def _api_error(err: AsanaError) -> ApiError:
    m = re.search(r"HTTP (\d{3})", str(err))
    status = int(m.group(1)) if m else 0
    return ApiError("Asana", status, str(err)[:300])


async def _read(coro_fn, what: str):
    async def once():
        try:
            return await coro_fn()
        except AsanaError as err:
            raise _api_error(err) from err

    return await with_retries(once, f"Asana {what}")


def task_url(gid: str) -> str:
    return f"https://app.asana.com/0/0/{gid}"


@dataclass
class TaskState:
    status: str
    due: str  # YYYY-MM-DD или ''
    assignee: str


async def task_state(api: AsanaClient, gid: str, today: dt.date) -> TaskState:
    try:
        t = await _read(lambda: api.get_one(f"/tasks/{gid}", {"opt_fields": "completed,due_on,assignee.name"}),
                        "task")
    except ApiError as err:
        if err.status == 404:
            return TaskState(STATUS_GONE, "", "")
        raise
    due = t.get("due_on") or ""
    if t.get("completed"):
        st = STATUS_DONE
    elif due and due < today.isoformat():
        st = STATUS_LATE
    else:
        st = STATUS_WORK
    return TaskState(st, due, (t.get("assignee") or {}).get("name") or "")


async def projects_by_number(api: AsanaClient, ws: str, number: str) -> list[dict]:
    """Проекты Asana объекта: сначала полный номер («379-02»), потом основа («379»)."""
    projs = await _read(lambda: all_projects(api, ws), "projects")
    full = number.upper()
    base = full.split("-")[0]
    exact = [p for p in projs if project_name_number(p.get("name", ""))[1] == full]
    if exact:
        return exact
    return [p for p in projs if project_name_number(p.get("name", ""))[0] == base]


async def assignee_gid(api: AsanaClient, ws: str, person: Person) -> str | None:
    u = await _read(lambda: resolve_person(api, ws, person), "users")
    return (u or {}).get("gid")


async def create_task(api: AsanaClient, ws: str, *, name: str, assignee: str | None, due: str,
                      notes: str, projects: list[str]) -> str:
    data = {"name": name, "notes": notes, "workspace": ws}
    if assignee:
        data["assignee"] = assignee
    if due:
        data["due_on"] = due
    if projects:
        data["projects"] = projects
    for attempt, pause in enumerate((5, 15, 30, None)):
        try:
            t = await api.write("POST", "/tasks", data)
            return t["gid"]
        except AsanaError as err:
            if "HTTP 429" in str(err) and pause is not None:
                log.warning("Asana 429 при создании задачи — жду %s с", pause)
                await asyncio.sleep(pause)
                continue
            raise _api_error(err) from err
    raise ApiError("Asana", 429, "лимит запросов")


def personal_project(key: str) -> str:
    p = ALL_BY_KEY.get(key)
    return p.personal_project_gid if p else ""


def personal_projects() -> list[tuple[str, str]]:
    """[(ключ сотрудника, gid проекта)] — для выбора «куда поставить»."""
    return [(p.key, p.personal_project_gid) for p in ALL_BY_KEY.values() if p.personal_project_gid]
