"""Всё, что нужно обработчикам: база, ИИ, Google, настройки и состояние диалогов в памяти."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from meetbot.config import MeetConfig
from meetbot.db import Db


@dataclass
class Draft:
    """Задача, предложенная к постановке в Asana (до нажатия «Поставить»)."""
    aid: int
    meeting_id: str
    text: str
    assignee_key: str
    assignee_raw: str
    due: str                      # YYYY-MM-DD
    due_default: bool             # срок не прозвучал — +3 рабочих дня
    project_number: str
    projects: list[tuple[str, str]] = field(default_factory=list)   # [(gid, название)] — куда ставим
    options: list[tuple[str, str]] = field(default_factory=list)    # варианты выбора проекта
    note: str = ""                # «проект 379 не найден в Asana» и т.п.
    need_place: bool = False      # нужно выбрать проект кнопками
    resolved: bool = False        # проекты уже подобраны
    done_gid: str = ""
    skipped: bool = False


@dataclass
class Services:
    config: MeetConfig
    db: Db
    ai: object = None             # MeetAI или None (нет ключа Claude)
    google: object = None
    health: object = None
    corporate_bot: object = None  # aiogram.Bot корпоративного бота — для напоминаний
    billing: object = None        # MeetBilling — учёт расходов на Claude
    drafts: dict[int, dict[int, Draft]] = field(default_factory=dict)  # tg_id → {aid: Draft}
    editing: dict[int, int] = field(default_factory=dict)             # tg_id → aid
    qa_mode: dict[int, tuple[str, dt.datetime]] = field(default_factory=dict)  # tg_id → (meeting_id, последнее)
    creating: set[int] = field(default_factory=set)                    # aid, которые сейчас ставятся

    def reset_user(self, tg_id: int) -> None:
        self.editing.pop(tg_id, None)
        self.qa_mode.pop(tg_id, None)
