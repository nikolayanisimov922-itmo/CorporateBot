"""База бота встреч: SQLite, data/meetbot.db (ТЗ, раздел 6).

Запросы короткие и локальные, поэтому sqlite3 вызывается напрямую (один процесс,
одно соединение, блокировка от параллельных обращений).

ДОСТУП: всё, что руководитель видит, выбирается через meetings_for / meeting_for /
agreement_for — с фильтром по его почте в таблице участников (раздел 5).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',      -- UTC, ISO
    duration_min REAL,
    summary TEXT NOT NULL DEFAULT '',
    summary_source TEXT NOT NULL DEFAULT '',  -- tldv | ai | ''
    transcript TEXT NOT NULL DEFAULT '',
    doc_url TEXT NOT NULL DEFAULT '',
    tldv_url TEXT NOT NULL DEFAULT '',
    series_id TEXT NOT NULL DEFAULT '',
    calendar_event_id TEXT NOT NULL DEFAULT '',
    conference_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',       -- new | waiting_notes | sent | skipped | error
    note TEXT NOT NULL DEFAULT '',            -- причина пропуска / последняя ошибка
    attempts INTEGER NOT NULL DEFAULT 0,
    agreements_done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meeting_participants (
    meeting_id TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (meeting_id, email)
);
CREATE TABLE IF NOT EXISTS deliveries (
    meeting_id TEXT NOT NULL,
    tg_id INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    message_id INTEGER,
    PRIMARY KEY (meeting_id, tg_id)
);
CREATE TABLE IF NOT EXISTS agreements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id TEXT NOT NULL,
    text TEXT NOT NULL,
    assignee_key TEXT NOT NULL DEFAULT '',
    assignee_raw TEXT NOT NULL DEFAULT '',
    due_date TEXT NOT NULL DEFAULT '',
    due_raw TEXT NOT NULL DEFAULT '',
    important INTEGER NOT NULL DEFAULT 0,
    project_number TEXT NOT NULL DEFAULT '',
    asana_task_gid TEXT NOT NULL DEFAULT '',
    asana_status_cache TEXT NOT NULL DEFAULT '',
    last_digest_at TEXT NOT NULL DEFAULT '',
    last_digest_status TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS dialog (
    tg_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS digests (
    event_key TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_part_email ON meeting_participants(email);
CREATE INDEX IF NOT EXISTS idx_agr_meeting ON agreements(meeting_id);
"""

MEETING_COLS = ("id", "title", "started_at", "duration_min", "summary", "summary_source", "transcript",
                "doc_url", "tldv_url", "series_id", "calendar_event_id", "conference_id", "status",
                "note", "attempts", "agreements_done", "created_at", "sent_at")
LIGHT_COLS = tuple(c for c in MEETING_COLS if c != "transcript")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _emails(email: str | tuple[str, ...]) -> tuple[str, ...]:
    items = (email,) if isinstance(email, str) else tuple(email)
    return tuple(e.lower() for e in items if e) or ("",)


def parse_iso(s: str) -> dt.datetime | None:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


@dataclass
class MeetingRow:
    id: str
    title: str
    started_at: str
    duration_min: float | None
    summary: str
    summary_source: str
    doc_url: str
    tldv_url: str
    series_id: str
    calendar_event_id: str
    conference_id: str
    status: str
    note: str
    attempts: int
    agreements_done: int
    created_at: str
    sent_at: str
    transcript: str = ""

    @property
    def start(self) -> dt.datetime | None:
        return parse_iso(self.started_at)

    @property
    def link(self) -> str:
        return self.doc_url or self.tldv_url


@dataclass
class Agreement:
    id: int
    meeting_id: str
    text: str
    assignee_key: str
    assignee_raw: str
    due_date: str
    due_raw: str
    important: int
    project_number: str
    asana_task_gid: str
    asana_status_cache: str
    last_digest_at: str
    last_digest_status: str


AGR_COLS = tuple(Agreement.__dataclass_fields__)


class Db:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # --- служебное ----------------------------------------------------------------------
    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def get_state(self, key: str, default=None):
        rows = self._all("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_state(self, key: str, value) -> None:
        self._exec("INSERT INTO state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False)))

    # --- встречи ------------------------------------------------------------------------
    def has_meeting(self, mid: str) -> bool:
        return bool(self._all("SELECT 1 FROM meetings WHERE id=?", (mid,)))

    def add_meeting(self, mid: str, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in MEETING_COLS}
        fields.setdefault("created_at", iso(utcnow()))
        cols = ["id", *fields]
        self._exec(f"INSERT OR IGNORE INTO meetings({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                   (mid, *fields.values()))

    def fill_started_at(self, mid: str, started_at: str) -> bool:
        """Дописать время начала встрече, у которой его нет (до 23.12 дата tl;dv не читалась)."""
        cur = self._exec("UPDATE meetings SET started_at=? WHERE id=? AND started_at=''", (started_at, mid))
        return bool(getattr(cur, "rowcount", 0))

    def clean_old_summaries(self, clean) -> int:
        """Разово почистить summary, сохранённые со ссылками tl;dv «[01:34](/app/…)» (до 25.12)."""
        rows = self._all("SELECT id, summary FROM meetings WHERE summary LIKE '%](/app/%' "
                         "OR summary LIKE '%- [ ]%'")
        for r in rows:
            self._exec("UPDATE meetings SET summary=? WHERE id=?", (clean(r["summary"]), r["id"]))
        return len(rows)

    def update_meeting(self, mid: str, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in MEETING_COLS and k != "id"}
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE meetings SET {sets} WHERE id=?", (*fields.values(), mid))

    def _row(self, r: sqlite3.Row, with_transcript: bool) -> MeetingRow:
        d = {k: r[k] for k in r.keys()}
        if not with_transcript:
            d["transcript"] = ""
        return MeetingRow(**d)

    def meeting(self, mid: str, with_transcript: bool = False) -> MeetingRow | None:
        cols = MEETING_COLS if with_transcript else LIGHT_COLS
        rows = self._all(f"SELECT {','.join(cols)} FROM meetings WHERE id=?", (mid,))
        return self._row(rows[0], with_transcript) if rows else None

    def sent_since(self, since: dt.datetime) -> list[MeetingRow]:
        """Отправленные встречи, добавленные с даты since (для очереди после /start)."""
        return [self._row(r, False) for r in self._all(
            f"SELECT {','.join(LIGHT_COLS)} FROM meetings WHERE status='sent' AND created_at>=? "
            "ORDER BY started_at", (iso(since),))]

    def meetings_in_status(self, *statuses: str) -> list[MeetingRow]:
        q = ",".join("?" * len(statuses))
        return [self._row(r, False) for r in self._all(
            f"SELECT {','.join(LIGHT_COLS)} FROM meetings WHERE status IN ({q}) ORDER BY started_at", statuses)]

    def meetings_needing_agreements(self) -> list[MeetingRow]:
        return [self._row(r, False) for r in self._all(
            f"SELECT {','.join(LIGHT_COLS)} FROM meetings WHERE status='sent' AND agreements_done=0 "
            "ORDER BY started_at")]

    def status_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self._all("SELECT status, COUNT(*) n FROM meetings GROUP BY status")}

    # --- участники и доступ --------------------------------------------------------------
    def set_participants(self, mid: str, people: list[tuple[str, str]]) -> None:
        with self.lock:
            for email, name in people:
                email = (email or "").strip().lower()
                if email:
                    self.conn.execute(
                        "INSERT INTO meeting_participants(meeting_id, email, name) VALUES(?,?,?) "
                        "ON CONFLICT(meeting_id, email) DO UPDATE SET name=CASE WHEN excluded.name<>'' "
                        "THEN excluded.name ELSE meeting_participants.name END",
                        (mid, email, name or ""))
            self.conn.commit()

    def participants(self, mid: str) -> list[tuple[str, str]]:
        return [(r["email"], r["name"]) for r in self._all(
            "SELECT email, name FROM meeting_participants WHERE meeting_id=? ORDER BY rowid", (mid,))]

    def meetings_for(self, email: str | tuple[str, ...], since: dt.datetime | None = None,
                     until: dt.datetime | None = None, statuses: tuple[str, ...] = ("sent",)) -> list[MeetingRow]:
        """Встречи, где почта (одна из почт) есть среди участников. Новые сверху."""
        emails = _emails(email)
        sql = (f"SELECT {','.join('m.' + c for c in LIGHT_COLS)} FROM meetings m "
               "WHERE m.id IN (SELECT meeting_id FROM meeting_participants "
               f"WHERE email IN ({','.join('?' * len(emails))})) "
               f"AND m.status IN ({','.join('?' * len(statuses))})")
        args: list = [*emails, *statuses]
        if since:
            sql += " AND m.started_at>=?"
            args.append(iso(since))
        if until:
            sql += " AND m.started_at<?"
            args.append(iso(until))
        sql += " ORDER BY m.started_at DESC"
        return [self._row(r, False) for r in self._all(sql, tuple(args))]

    def meeting_for(self, mid: str, email: str | tuple[str, ...], with_transcript: bool = False) -> MeetingRow | None:
        """Встреча, только если почта (одна из почт) среди участников; иначе None."""
        emails = _emails(email)
        if not self._all(f"SELECT 1 FROM meeting_participants WHERE meeting_id=? "
                         f"AND email IN ({','.join('?' * len(emails))})", (mid, *emails)):
            return None
        m = self.meeting(mid, with_transcript)
        return m if m and m.status == "sent" else None

    # --- доставка --------------------------------------------------------------------------
    def delivered_to(self, mid: str) -> set[int]:
        return {r["tg_id"] for r in self._all("SELECT tg_id FROM deliveries WHERE meeting_id=?", (mid,))}

    def undelivered_for(self, email: str, tg_id: int, since: dt.datetime) -> list[MeetingRow]:
        """Отправленные встречи руководителя, которые до него не дошли (не нажал /start)."""
        return [self._row(r, False) for r in self._all(
            f"SELECT {','.join('m.' + c for c in LIGHT_COLS)} FROM meetings m "
            "JOIN meeting_participants p ON p.meeting_id=m.id AND lower(p.email)=? "
            "WHERE m.status='sent' AND m.created_at>=? "
            "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.meeting_id=m.id AND d.tg_id=?) "
            "ORDER BY m.started_at", (email.lower(), iso(since), tg_id))]

    def release_unreachable_errors(self) -> int:
        """Встречи, упавшие до 23.12 из-за «chat not found», считаются отправленными:
        тем, кто нажал /start, они дошли, остальным уйдут после /start."""
        cur = self._exec("UPDATE meetings SET status='sent', note='' WHERE status='error' "
                         "AND note LIKE '%chat not found%' AND summary!=''")
        return cur.rowcount or 0

    def add_delivery(self, mid: str, tg_id: int, message_id: int | None) -> None:
        self._exec("INSERT OR IGNORE INTO deliveries(meeting_id, tg_id, sent_at, message_id) VALUES(?,?,?,?)",
                   (mid, tg_id, iso(utcnow()), message_id))

    # --- договорённости ----------------------------------------------------------------------
    def replace_agreements(self, mid: str, items: list[dict]) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM agreements WHERE meeting_id=? AND asana_task_gid=''", (mid,))
            for it in items:
                self.conn.execute(
                    "INSERT INTO agreements(meeting_id, text, assignee_key, assignee_raw, due_date, due_raw, "
                    "important, project_number) VALUES(?,?,?,?,?,?,?,?)",
                    (mid, it.get("text", ""), it.get("assignee_key", ""), it.get("assignee_raw", ""),
                     it.get("due_date", ""), it.get("due_raw", ""), 1 if it.get("important") else 0,
                     it.get("project_number", "")))
            self.conn.execute("UPDATE meetings SET agreements_done=1 WHERE id=?", (mid,))
            self.conn.commit()

    def agreements(self, mid: str) -> list[Agreement]:
        return [Agreement(**{k: r[k] for k in AGR_COLS}) for r in self._all(
            f"SELECT {','.join(AGR_COLS)} FROM agreements WHERE meeting_id=? ORDER BY id", (mid,))]

    def agreement(self, aid: int) -> Agreement | None:
        rows = self._all(f"SELECT {','.join(AGR_COLS)} FROM agreements WHERE id=?", (aid,))
        return Agreement(**{k: rows[0][k] for k in AGR_COLS}) if rows else None

    def agreement_for(self, aid: int, email: str | tuple[str, ...]) -> Agreement | None:
        a = self.agreement(aid)
        return a if a and self.meeting_for(a.meeting_id, email) else None

    def update_agreement(self, aid: int, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in AGR_COLS and k != "id"}
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE agreements SET {sets} WHERE id=?", (*fields.values(), aid))

    def set_task_gid_if_empty(self, aid: int, gid: str) -> bool:
        """Записывает gid задачи, только если его ещё нет (защита от дублей)."""
        cur = self._exec("UPDATE agreements SET asana_task_gid=? WHERE id=? AND asana_task_gid=''", (gid, aid))
        return cur.rowcount == 1

    # --- диалог -----------------------------------------------------------------------------
    def add_dialog(self, tg_id: int, role: str, text: str) -> None:
        self._exec("INSERT INTO dialog(tg_id, role, text, ts) VALUES(?,?,?,?)", (tg_id, role, text[:4000], iso(utcnow())))
        self._exec("DELETE FROM dialog WHERE tg_id=? AND rowid NOT IN "
                   "(SELECT rowid FROM dialog WHERE tg_id=? ORDER BY rowid DESC LIMIT 12)", (tg_id, tg_id))

    def dialog(self, tg_id: int, limit: int = 6, max_age_min: int = 60) -> list[tuple[str, str]]:
        since = iso(utcnow() - dt.timedelta(minutes=max_age_min))
        rows = self._all("SELECT role, text FROM dialog WHERE tg_id=? AND ts>=? ORDER BY rowid DESC LIMIT ?",
                         (tg_id, since, limit))
        return [(r["role"], r["text"]) for r in reversed(rows)]

    def clear_dialog(self, tg_id: int) -> None:
        self._exec("DELETE FROM dialog WHERE tg_id=?", (tg_id,))

    # --- дайджесты ------------------------------------------------------------------------
    def digest_sent(self, key: str) -> bool:
        return bool(self._all("SELECT 1 FROM digests WHERE event_key=?", (key,)))

    def mark_digest(self, key: str) -> None:
        self._exec("INSERT OR IGNORE INTO digests(event_key, sent_at) VALUES(?,?)", (key, iso(utcnow())))

    def series_meetings(self, series_id: str, title_key: str, before: dt.datetime) -> list[MeetingRow]:
        """Прошлые отправленные встречи серии (по recurringEventId или названию). Новые сверху."""
        rows = self._all(f"SELECT {','.join(LIGHT_COLS)} FROM meetings WHERE status='sent' AND started_at<? "
                         "ORDER BY started_at DESC LIMIT 200", (iso(before),))
        from meetbot.textutil import title_key as tk

        out = []
        for r in rows:
            m = self._row(r, False)
            if (series_id and m.series_id == series_id) or (title_key and tk(m.title) == title_key):
                out.append(m)
        return out
