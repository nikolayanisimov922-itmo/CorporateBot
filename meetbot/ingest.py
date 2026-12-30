"""Цикл раз в 5 минут: забрать встречи из tl;dv → обработать → отправить (ТЗ, разделы 4, 7).

Встреча проходит путь: new → (waiting_notes) → sent | skipped | error.
Обработанной считается только после доставки всем руководителям-участникам (deliveries).
Договорённости извлекаются после отправки, молча (пользователю ничего не пишем).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import pathlib
from dataclasses import replace

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import BufferedInputFile

from app.people import ALL_PEOPLE, match_person
from meetbot.config import MANAGERS, SUBSCRIBERS, Manager, MeetConfig, Subscriber
from meetbot.db import Db, MeetingRow, iso, parse_iso, utcnow
from meetbot.google_api import Google, GoogleNotConfigured, event_emails
from meetbot.health import Health
from meetbot.retry import ApiError
from meetbot.sample import Sanitizer
from meetbot.textutil import fit_message, fmt_dt, norm_number, parse_date, title_key
from meetbot.tldv import TldvClient
from meetbot.tldv_parse import FormatError, clean_summary, meeting_list, parse_meeting, parse_notes, parse_transcript, total_pages

log = logging.getLogger(__name__)

FIRST_RUN_LOOKBACK = dt.timedelta(days=2)   # при первом запуске берём встречи за 2 дня
MAX_AGE = dt.timedelta(days=21)
MAX_PAGES = 5
NOTES_WAIT = dt.timedelta(hours=3)          # В8: нет notes за 3 часа — summary делает ИИ
TRANSCRIPT_WAIT = dt.timedelta(hours=8)     # транскрипта нет 8 часов — пропускаем
MIN_SECONDS = 60                            # В9: короче минуты — пропускаем
MIN_WORDS = 25
GOOGLE_GIVE_UP_ATTEMPTS = 6                 # ~30 минут сбоев Google — шлём со ссылкой tl;dv
ERROR_ATTEMPTS = 5
SAMPLES_DIR = pathlib.Path("data") / "meetbot_samples"

_PEOPLE_BY_EMAIL = {p.email.lower(): p for p in ALL_PEOPLE if p.email}


def display_name(email: str, name: str) -> str:
    p = _PEOPLE_BY_EMAIL.get(email.lower())
    if p:
        return p.name
    for m in MANAGERS:
        if m.email.lower() == email.lower():
            return m.name
    return name or email.split("@")[0]


def copies_enabled(db) -> bool:
    from meetbot.access import mirror_enabled

    return mirror_enabled(db)


def subscribers_for(title: str) -> list[Subscriber]:
    """Кому из сотрудников нужна копия этой встречи (по названию серии)."""
    key = title_key(title)
    return [s for s in SUBSCRIBERS if key in {title_key(t) for t in s.series}]


async def deliver_subscriber_backlog(db, bot, sub: Subscriber) -> int:
    """После /start сотрудника — его планёрки за 14 дней, которые до него не дошли."""
    sent = 0
    since = utcnow() - dt.timedelta(days=BACKLOG_DAYS)
    for m in db.sent_since(since):
        if sub not in subscribers_for(m.title) or sub.tg_id in db.delivered_to(m.id):
            continue
        try:
            msg = await bot.send_message(sub.tg_id, build_message(m, None, db.participants(m.id)),
                                         parse_mode=None, disable_web_page_preview=True)
        except (TelegramForbiddenError, TelegramBadRequest) as err:
            log.warning("Очередь планёрок для %s: %s", sub.name, err)
            break
        db.add_delivery(m.id, sub.tg_id, getattr(msg, "message_id", None))
        sent += 1
    db.set_state(f"no_start:{sub.tg_id}", False)
    if sent:
        log.info("После /start отправлено планёрок из очереди: %s — %d", sub.name, sent)
    return sent


def managers_in(emails: set[str]) -> list[Manager]:
    return [m for m in MANAGERS if m.email.lower() in emails]


BACKLOG_DAYS = 14


def is_unreachable(err: Exception) -> bool:
    """Руководитель ещё не открыл бота встреч (или заблокировал его)."""
    if isinstance(err, TelegramForbiddenError):
        return True
    return isinstance(err, TelegramBadRequest) and "chat not found" in str(err).lower()


async def deliver_backlog(db, bot, mgr: Manager) -> int:
    """После /start — прислать руководителю встречи, которые не дошли, пока он не нажал /start."""
    sent = 0
    for m in db.undelivered_for(mgr.email, mgr.tg_id, utcnow() - dt.timedelta(days=BACKLOG_DAYS)):
        try:
            msg = await bot.send_message(mgr.tg_id, build_message(m, mgr, db.participants(m.id)),
                                         parse_mode=None, disable_web_page_preview=True)
        except (TelegramForbiddenError, TelegramBadRequest) as err:
            log.warning("Очередь встреч для %s: %s", mgr.name, err)
            break
        db.add_delivery(m.id, mgr.tg_id, getattr(msg, "message_id", None))
        sent += 1
    db.set_state(f"no_start:{mgr.tg_id}", False)
    if sent:
        log.info("После /start отправлено встреч из очереди: %s — %d", mgr.name, sent)
    return sent


def build_message(m: MeetingRow, mgr: Manager | None, participants: list[tuple[str, str]]) -> str:
    """Одно сообщение руководителю: название, дата и время, участники, summary, ссылка (раздел 7)."""
    names = ", ".join(display_name(e, n) for e, n in participants) or "—"
    dur = f" · {round(m.duration_min)} мин" if m.duration_min else ""
    head = (f"🎧 {m.title}\n🗓 {fmt_dt(m.start, mgr.extra_tz if mgr else '')}{dur}\n👥 {names}\n\n")
    body = m.summary or "Краткого содержания нет."
    if m.summary_source == "ai":
        body = "ℹ️ summary tl;dv не пришло — краткое содержание сделал бот.\n\n" + body
    tail = f"\n\n📄 Полный транскрипт:\n{m.link}"
    return fit_message(head, body, tail)


def doc_text(m: MeetingRow, participants: list[tuple[str, str]], transcript: str) -> str:
    names = ", ".join(display_name(e, n) for e, n in participants) or "—"
    return (f"{m.title}\n{fmt_dt(m.start)}\nУчастники: {names}\n"
            + (f"Запись tl;dv: {m.tldv_url}\n" if m.tldv_url else "")
            + f"\nКРАТКОЕ СОДЕРЖАНИЕ\n{m.summary or '—'}\n\nТРАНСКРИПТ\n{transcript}\n")


class Ingestor:
    def __init__(self, config: MeetConfig, db: Db, bot, health: Health, google: Google | None,
                 ai=None, tldv_factory=TldvClient) -> None:
        self.config = config
        self.db = db
        self.bot = bot
        self.health = health
        self.google = google
        self.ai = ai
        self.tldv_factory = tldv_factory
        self.lock = asyncio.Lock()

    # --- цикл ---------------------------------------------------------------------------------
    async def run_cycle(self) -> None:
        if self.lock.locked():
            log.warning("Предыдущий цикл ещё идёт — пропускаю")
            return
        async with self.lock:
            if not self.config.tldv_api_key:
                return
            if not self.db.get_state("summaries_cleaned_v2"):
                n = self.db.clean_old_summaries(clean_summary)
                self.db.set_state("summaries_cleaned_v2", True)
                if n:
                    log.info("Почищены summary от ссылок tl;dv: %d", n)
            if self.db.release_unreachable_errors():
                log.info("Встречи с ошибкой «chat not found» переведены в отправленные")
            async with self.tldv_factory(self.config.tldv_api_key, self.config.tldv_base_url) as api:
                await self._fetch(api)
                for m in self.db.meetings_in_status("new", "waiting_notes"):
                    try:
                        await self._process(api, m)
                    except Exception as err:  # noqa: BLE001
                        await self._failed(m, err)
            await self._agreements()
            self.db.set_state("last_cycle", iso(utcnow()))

    async def _fetch(self, api) -> None:
        cutoff = parse_iso(self.db.get_state("cutoff", "") or "")
        if cutoff is None:
            cutoff = utcnow() - FIRST_RUN_LOOKBACK
            self.db.set_state("cutoff", iso(cutoff))
        cutoff = max(cutoff, utcnow() - MAX_AGE)
        try:
            page, pages = 1, 1
            while page <= min(pages, MAX_PAGES):
                data = await api.meetings({"page": page})
                pages = total_pages(data)
                items = meeting_list(data)
                older = 0
                for raw in items:
                    meta = parse_meeting(raw)
                    if meta.started_at and meta.started_at < cutoff:
                        older += 1
                        continue
                    self._register(meta, raw)
                if not items or older == len(items):
                    break
                page += 1
            await self.health.ok("tl;dv")
        except (ApiError, FormatError) as err:
            log.warning("tl;dv: список встреч: %s", err)
            await self.health.fail("tl;dv", err)

    def _register(self, meta, raw: dict) -> None:
        if self.db.has_meeting(meta.id):
            if meta.started_at and self.db.fill_started_at(meta.id, iso(meta.started_at)):
                log.info("Встреча %s: дописано время начала %s", meta.id, meta.started_at)
            return
        self.db.add_meeting(meta.id, title=meta.title, started_at=iso(meta.started_at) if meta.started_at else "",
                            duration_min=meta.duration_min, tldv_url=meta.url, conference_id=meta.conference_id,
                            status="new")
        self.db.set_participants(meta.id, meta.people)
        log.info("Новая встреча %s (%s), участников %d", meta.id, meta.started_at, len(meta.people))
        if not self.db.get_state("sample_meta"):
            self.db.set_state("sample_meta", {"id": meta.id, "meeting": raw})

    # --- одна встреча ------------------------------------------------------------------------
    async def _process(self, api, m: MeetingRow) -> None:
        start = m.start or parse_iso(m.created_at) or utcnow()
        end = start + dt.timedelta(minutes=m.duration_min or 0)
        now = utcnow()

        raw_tr = await self._get_optional(api.transcript, m.id)
        tr = parse_transcript(raw_tr) if raw_tr is not None else None
        if tr is None or not tr.text:
            if now - end > TRANSCRIPT_WAIT:
                self._skip(m, "транскрипт так и не появился")
            return
        if (tr.seconds and tr.seconds < MIN_SECONDS) or tr.words < MIN_WORDS:
            self._skip(m, f"пустая или короткая запись ({int(tr.seconds)} с, {tr.words} слов)")
            return

        raw_notes = await self._get_optional(api.notes, m.id)
        await self._maybe_send_sample(m.id, raw_tr, raw_notes)
        summary = parse_notes(raw_notes) if raw_notes is not None else ""
        source = "tldv" if summary else ""
        if not summary:
            if now - end < NOTES_WAIT:
                self.db.update_meeting(m.id, status="waiting_notes", transcript=tr.text,
                                       duration_min=m.duration_min or (tr.seconds / 60 if tr.seconds else None))
                return
            if self.ai is not None:
                try:
                    summary, source = await self.ai.summarize(m.title, tr.text), "ai"
                    await self.health.ok("Claude")
                except Exception as err:  # noqa: BLE001
                    await self.health.fail("Claude", err)
                    raise
        self.db.update_meeting(m.id, transcript=tr.text, summary=summary, summary_source=source,
                               duration_min=m.duration_min or (tr.seconds / 60 if tr.seconds else None))

        await self._calendar(m)
        participants = self.db.participants(m.id)
        mgrs = managers_in({e for e, _ in participants})
        if not mgrs:
            self._skip(m, "среди участников нет Ивана или Александра")
            return

        m = self.db.meeting(m.id)
        if not m.doc_url:
            await self._make_doc(m, participants, tr.text, mgrs)
            m = self.db.meeting(m.id)
            if not m.doc_url and m.attempts < GOOGLE_GIVE_UP_ATTEMPTS and self.google and self.google.configured:
                return  # Google временно не работает — попробуем в следующем цикле
        await self._deliver(m, participants, mgrs)

    async def _get_optional(self, call, mid: str):
        """Ответ tl;dv или None, если ещё не готово (404)."""
        try:
            return await call(mid)
        except ApiError as err:
            if err.status == 404:
                return None
            raise

    async def _calendar(self, m: MeetingRow) -> None:
        """Событие календаря бота: участники (если tl;dv их не дал) и серия для дайджеста."""
        if not (self.google and self.google.configured and m.conference_id) or m.calendar_event_id:
            return
        try:
            ev = await self.google.find_event(m.conference_id, m.start)
            await self.health.ok("Google")
        except (ApiError, GoogleNotConfigured) as err:
            await self.health.fail("Google", err)
            if not self.db.participants(m.id):
                raise
            return
        if not ev:
            return
        self.db.update_meeting(m.id, calendar_event_id=ev.get("id", ""), series_id=ev.get("recurringEventId", ""))
        if not self.db.participants(m.id):
            self.db.set_participants(m.id, event_emails(ev))

    async def _make_doc(self, m: MeetingRow, participants, transcript: str, mgrs: list[Manager]) -> None:
        if not (self.google and self.google.configured):
            return  # без Google — ссылка на запись tl;dv
        title = f"{m.title} — {fmt_dt(m.start).split(',')[0]}"
        try:
            url, folder = await self.google.create_doc(title, doc_text(m, participants, transcript),
                                                       self.config.drive_folder_id,
                                                       [g.email for g in mgrs] + [s.email for s in subscribers_for(m.title)])
            self.db.update_meeting(m.id, doc_url=url)
            if self.config.drive_folder_id and folder != self.config.drive_folder_id and \
                    not self.db.get_state("folder_warned"):
                self.db.set_state("folder_warned", True)
                await self.health.alert("⚠️ Бот встреч: нет доступа к папке MEETBOT_DRIVE_FOLDER_ID — "
                                        "транскрипты кладу в свою папку bot@ «Транскрипты встреч руководителей».")
            await self.health.ok("Google")
        except (ApiError, GoogleNotConfigured) as err:
            log.warning("Google Doc для %s: %s", m.id, err)
            self.db.update_meeting(m.id, attempts=m.attempts + 1, note=f"Google: {err}"[:300])
            await self.health.fail("Google", err)

    async def _deliver(self, m: MeetingRow, participants, mgrs: list[Manager]) -> None:
        done = self.db.delivered_to(m.id)
        waiting: list[str] = []
        for mgr in mgrs:
            if mgr.tg_id in done:
                continue
            try:
                msg = await self.bot.send_message(mgr.tg_id, build_message(m, mgr, participants),
                                                  parse_mode=None, disable_web_page_preview=True)
                self.db.add_delivery(m.id, mgr.tg_id, getattr(msg, "message_id", None))
                done.add(mgr.tg_id)
                log.info("Встреча %s отправлена: %s", m.id, mgr.name)
            except (TelegramForbiddenError, TelegramBadRequest) as err:
                if not is_unreachable(err):
                    log.warning("Telegram отклонил сообщение по встрече %s: %s", m.id, err)
                    raise
                log.info("Встреча %s: %s не нажал /start — отправлю после /start", m.id, mgr.name)
                waiting.append(mgr.name)
                key = f"no_start:{mgr.tg_id}"
                if not self.db.get_state(key):
                    self.db.set_state(key, True)
                    await self.health.alert(f"⚠️ Бот встреч не может написать: {mgr.name} не нажал /start "
                                            "в боте встреч. Его встречи придут сразу, как только нажмёт.")
        got = [g.name for g in mgrs]
        for sub in subscribers_for(m.title):  # копия планёрки сотруднику (например, Еве)
            if sub.tg_id in done:
                continue
            try:
                msg = await self.bot.send_message(sub.tg_id, build_message(m, None, participants),
                                                  parse_mode=None, disable_web_page_preview=True)
                self.db.add_delivery(m.id, sub.tg_id, getattr(msg, "message_id", None))
                done.add(sub.tg_id)
                got.append(sub.name)
                log.info("Встреча %s: копия отправлена %s", m.id, sub.name)
            except (TelegramForbiddenError, TelegramBadRequest) as err:
                if not is_unreachable(err):
                    log.warning("Копия встречи %s для %s: %s", m.id, sub.name, err)
                    continue
                waiting.append(sub.name)
                key = f"no_start:{sub.tg_id}"
                if not self.db.get_state(key):
                    self.db.set_state(key, True)
                    await self.health.alert(f"⚠️ Бот встреч не может написать: {sub.name} не нажал(а) /start "
                                            "в боте встреч. Копии планёрок придут, как только нажмёт.")
        # Встреча считается отправленной: кто не нажал /start, получит её из очереди при /start.
        note = f"ждёт /start: {', '.join(waiting)}" if waiting else ""
        self.db.update_meeting(m.id, status="sent", sent_at=iso(utcnow()), note=note)
        await self._admin_copy(m, participants, mgrs, done, got)

    async def _admin_copy(self, m: MeetingRow, participants, mgrs: list[Manager], done: set[int],
                          got: list[str] | None = None) -> None:
        """Николаю — копия того же сообщения (включается /copy_on, выключается /copy_off).
        Одна копия на встречу, даже если на ней были оба руководителя."""
        admin = self.config.admin_id
        if not admin or not copies_enabled(self.db) or admin in done:
            return
        whom = ", ".join(got or [g.name for g in mgrs])
        head = f"📋 Копия для контроля · ушло: {whom}\n\n"
        try:
            msg = await self.bot.send_message(admin, head + build_message(m, replace(mgrs[0], extra_tz=""),
                                                                          participants),
                                              parse_mode=None, disable_web_page_preview=True)
        except (TelegramForbiddenError, TelegramBadRequest) as err:
            log.warning("Копия встречи %s админу не ушла: %s", m.id, err)
            return
        self.db.add_delivery(m.id, admin, getattr(msg, "message_id", None))

    def _skip(self, m: MeetingRow, why: str) -> None:
        log.info("Встреча %s пропущена: %s", m.id, why)
        self.db.update_meeting(m.id, status="skipped", note=why)

    async def _failed(self, m: MeetingRow, err: Exception) -> None:
        attempts = m.attempts + 1
        log.exception("Встреча %s: ошибка обработки (попытка %d)", m.id, attempts)
        if isinstance(err, ApiError) and err.source == "tl;dv":
            await self.health.fail("tl;dv", err)
        if attempts >= ERROR_ATTEMPTS and not isinstance(err, ApiError):
            self.db.update_meeting(m.id, status="error", attempts=attempts, note=str(err)[:300])
            kind = "формат ответа tl;dv не разобран" if isinstance(err, FormatError) else type(err).__name__
            await self.health.alert(f"❌ Бот встреч: встречу не удалось обработать ({html.escape(kind)}). "
                                    f"ID tl;dv: {m.id}. Ошибка: {html.escape(str(err)[:300])}")
        else:
            self.db.update_meeting(m.id, attempts=attempts, note=str(err)[:300])

    async def _maybe_send_sample(self, mid: str, raw_tr, raw_notes) -> None:
        """Первая настоящая встреча → образец без личных данных админу (уточнить разбор)."""
        meta = self.db.get_state("sample_meta")
        if not meta or meta.get("id") != mid or self.db.get_state("sample_sent"):
            return
        self.db.set_state("sample_sent", True)
        clean = Sanitizer()
        sample = {"meeting": clean(meta.get("meeting")), "transcript": clean(raw_tr), "notes": clean(raw_notes)}
        body = json.dumps(sample, ensure_ascii=False, indent=2)
        try:
            SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
            (SAMPLES_DIR / "first_meeting.json").write_text(body, encoding="utf-8")
        except OSError:
            log.exception("Не удалось сохранить образец")
        try:
            await self.bot.send_document(self.config.admin_id, BufferedInputFile(body.encode(), "tldv_first_meeting.json"),
                                         caption="🧪 Первая встреча из tl;dv — образец без личных данных. "
                                                 "Перешлите этот файл в чат с Claude.")
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить образец админу")

    # --- договорённости ------------------------------------------------------------------------
    async def _agreements(self) -> None:
        if self.ai is None:
            return
        people = [f"{p.name} ({', '.join(p.aliases[:4])})" for p in ALL_PEOPLE]
        for m in self.db.meetings_needing_agreements():
            fails = self.db.get_state(f"agr_fail:{m.id}", 0)
            if fails >= 3:
                continue
            full = self.db.meeting(m.id, with_transcript=True)
            parts = [display_name(e, n) for e, n in self.db.participants(m.id)]
            try:
                raw = await self.ai.extract_agreements(m.title, m.start, parts, people, full.transcript)
                await self.health.ok("Claude")
            except Exception as err:  # noqa: BLE001
                log.exception("Договорённости %s", m.id)
                self.db.set_state(f"agr_fail:{m.id}", fails + 1)
                await self.health.fail("Claude", err)
                if fails + 1 >= 3:
                    await self.health.alert(f"❌ Бот встреч: не удалось выделить договорённости встречи {m.id}: "
                                            f"{html.escape(str(err)[:200])}")
                continue
            self.db.replace_agreements(m.id, [normalize_agreement(a) for a in raw])
            log.info("Встреча %s: договорённостей %d", m.id, len(raw))


def normalize_agreement(a: dict) -> dict:
    raw_name = str(a.get("assignee") or "").strip()
    p = match_person(raw_name) if raw_name else None
    due = parse_date(str(a.get("due") or ""))
    num = norm_number(str(a.get("project_number") or ""))
    return {
        "text": str(a.get("text") or "").strip()[:500],
        "assignee_key": p.key if p else "",
        "assignee_raw": raw_name[:100],
        "due_date": due.isoformat() if due else "",
        "due_raw": str(a.get("due_raw") or "")[:100],
        "important": bool(a.get("important")),
        "project_number": num[:20],
    }
