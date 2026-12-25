"""Разбор ответов tl;dv.

Формат сверен с первой настоящей встречей (22.12.2026, образец без личных данных):
  встреча: id, name, happenedAt (строка JS Date: «Tue Dec 22 2026 12:00:00 GMT+0000
  (Coordinated Universal Time)»), duration (секунды), invitees [{name, email}],
  organizer {name, email}, url, extraProperties.conferenceId;
  транскрипт: {id, meetingId, data: [{startTime, endTime (секунды), speaker, text}]};
  notes: {markdownContent, structuredNotes, topics}.
Разбор оставлен терпимым (несколько возможных названий полей) на случай изменений API.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from meetbot.db import parse_iso


class FormatError(Exception):
    """Ответ tl;dv не удалось разобрать."""


def _first(d: dict, *keys, default=None):
    for k in keys:
        cur = d
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return default


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
# «Tue Dec 22 2026 12:00:00 GMT+0000 (Coordinated Universal Time)» — так tl;dv отдаёт happenedAt
_JS_DATE = re.compile(r"([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})\s+(\d{1,2}):(\d{2}):(\d{2})\s*(?:GMT|UTC)?([+-]\d{2}):?(\d{2})?")


def parse_js_date(value: str) -> dt.datetime | None:
    m = _JS_DATE.search(value or "")
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    mon, day, year, hh, mm, ss, oh, om = m.groups()
    sign = -1 if oh.startswith("-") else 1
    offset = dt.timedelta(hours=abs(int(oh)), minutes=int(om or 0)) * sign
    try:
        local = dt.datetime(int(year), _MONTHS[mon.lower()], int(day), int(hh), int(mm), int(ss),
                            tzinfo=dt.timezone(offset))
    except ValueError:
        return None
    return local.astimezone(dt.timezone.utc)


def _when(value) -> dt.datetime | None:
    if isinstance(value, (int, float)):
        sec = value / 1000 if value > 10 ** 11 else value
        return dt.datetime.fromtimestamp(sec, dt.timezone.utc)
    if isinstance(value, str):
        return parse_iso(value) or parse_js_date(value)
    return None


@dataclass
class TldvMeeting:
    id: str
    title: str
    started_at: dt.datetime | None
    duration_min: float | None
    url: str
    conference_id: str
    people: list[tuple[str, str]] = field(default_factory=list)  # (email, name)


def meeting_list(data) -> list[dict]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "data", "meetings", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    raise FormatError(f"список встреч: не нашёл results, ключи {list(data)[:10] if isinstance(data, dict) else type(data).__name__}")


def total_pages(data) -> int:
    if isinstance(data, dict):
        try:
            return int(data.get("pages") or 1)
        except (TypeError, ValueError):
            return 1
    return 1


def _people(raw) -> list[tuple[str, str]]:
    out = []
    for p in raw if isinstance(raw, list) else []:
        if isinstance(p, str) and "@" in p:
            out.append((p.strip().lower(), ""))
        elif isinstance(p, dict):
            email = _first(p, "email", "mail", "emailAddress") or ""
            name = _first(p, "name", "displayName", "fullName") or ""
            if isinstance(email, str) and "@" in email:
                out.append((email.strip().lower(), str(name)))
    return out


def parse_meeting(m: dict) -> TldvMeeting:
    if not isinstance(m, dict) or not m.get("id"):
        raise FormatError("встреча без id")
    duration = _first(m, "duration", "durationSeconds", "durationInSeconds")
    try:
        # Считаем, что tl;dv отдаёт секунды (уточнить по первому образцу). Для решений
        # («короткая запись») длительность не используется — только таймкоды транскрипта.
        dur = float(duration) / 60 if duration is not None else None
    except (TypeError, ValueError):
        dur = None
    people = _people(_first(m, "invitees", "participants", "attendees", default=[]))
    org = _first(m, "organizer", "owner", "host")
    if isinstance(org, dict):
        people += _people([org])
    seen, uniq = set(), []
    for email, name in people:
        if email not in seen:
            seen.add(email)
            uniq.append((email, name))
    return TldvMeeting(
        id=str(m["id"]),
        title=str(_first(m, "name", "title", "meetingName", "subject", default="") or "Встреча"),
        started_at=_when(_first(m, "happenedAt", "startedAt", "startTime", "start", "date", "createdAt")),
        duration_min=dur,
        url=str(_first(m, "url", "link", "meetingUrl", "shareUrl", default="") or ""),
        conference_id=str(_first(m, "extraProperties.conferenceId", "conferenceId",
                                 "extraProperties.meetingCode", default="") or ""),
        people=uniq,
    )


def _ts(value) -> str:
    if isinstance(value, (int, float)):
        sec = int(value / 1000) if value > 10 ** 6 else int(value)
        h, rem = divmod(sec, 3600)
        return f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60:02d}:{rem % 60:02d}"
    if isinstance(value, str):
        return value[:12]
    return ""


@dataclass
class Transcript:
    text: str            # «[01:23] Иван: …» построчно
    seconds: float       # длительность по таймкодам (0 — неизвестно)
    words: int


def parse_transcript(data) -> Transcript:
    """Транскрипт из ответа /transcript. Пустой список — Transcript с text=''."""
    if isinstance(data, str):
        return Transcript(data.strip(), 0, len(data.split()))
    segs = data
    if isinstance(data, dict):
        segs = _first(data, "data", "segments", "transcript", "results", "items", "sentences", default=None)
        if isinstance(segs, str):
            return Transcript(segs.strip(), 0, len(segs.split()))
        if segs is None:
            if any(k in data for k in ("data", "segments", "transcript", "results")):
                return Transcript("", 0, 0)
            raise FormatError(f"транскрипт: не нашёл сегменты, ключи {list(data)[:10]}")
    if not isinstance(segs, list):
        raise FormatError(f"транскрипт: неожиданный тип {type(segs).__name__}")
    lines, last, words = [], 0.0, 0
    for s in segs:
        if isinstance(s, str):
            lines.append(s)
            words += len(s.split())
            continue
        if not isinstance(s, dict):
            continue
        text = str(_first(s, "text", "content", "sentence", "words", default="") or "").strip()
        if not text:
            continue
        speaker = _first(s, "speaker", "speakerName", "name", "participant", default="")
        if isinstance(speaker, dict):
            speaker = _first(speaker, "name", "displayName", "email", default="")
        start = _first(s, "startTime", "start", "timestamp", "offset", "time")
        end = _first(s, "endTime", "end")
        for v in (end, start):
            if isinstance(v, (int, float)):
                last = max(last, v / 1000 if v > 10 ** 6 else v)
        stamp = _ts(start)
        lines.append(f"{'[' + stamp + '] ' if stamp else ''}{speaker or 'Участник'}: {text}")
        words += len(text.split())
    return Transcript("\n".join(lines), last, words)


def clean_summary(s: str) -> str:
    return _strip_md(s)


def _strip_md(s: str) -> str:
    """Markdown summary tl;dv → простой текст для Telegram (сообщения идут без разметки).
    Таймкод «[01:34](/app/meetings/…?t=94)» → «(01:34)»: время оставляем, ссылку tl;dv убираем."""
    s = re.sub(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]\([^)\s]*\)", r"(\1)", s)
    s = re.sub(r"\[([^\]]+)\]\((?!https?://)[^)\s]*\)", r"\1", s)  # прочие внутренние ссылки tl;dv
    s = re.sub(r"^(\s*)[-*]\s+\[[ xX]?\]\s+", r"\1• ", s, flags=re.M)  # «- [ ] задача» → «• задача»
    s = re.sub(r"^(\s*)[-*]\s+", r"\1• ", s, flags=re.M)
    s = re.sub(r"[ \t]+$", "", s, flags=re.M)
    s = re.sub(r"^#{1,6}\s*", "", s, flags=re.M)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", s)
    return s.strip()


def parse_notes(data) -> str:
    """Summary из ответа /notes. '' — notes пока нет."""
    if isinstance(data, str):
        return _strip_md(data)
    if isinstance(data, list):
        parts = [parse_notes(x) for x in data]
        return "\n".join(p for p in parts if p)
    if isinstance(data, dict):
        val = _first(data, "markdownContent", "content", "markdown", "notes", "summary", "text", "body", "data")
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            return parse_notes(val)
        return _strip_md(str(val))
    return ""
