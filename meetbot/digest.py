"""Дайджест за час до повторяющейся встречи (ТЗ, раздел 11).

Раз в 5 минут смотрим Календарь бота на ближайшие 70 минут. За 55–65 минут до встречи,
у которой есть прошлая встреча той же серии (recurringEventId или то же название),
руководитель-участник получает важные договорённости прошлой встречи (до 5) со статусом
из Asana. Пункт попадает, только если он новый или его статус изменился с прошлого
дайджеста. Нечего включать — дайджест не отправляется. Один дайджест на одно событие.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from app.asana_client import AsanaClient
from app.people import ALL_BY_KEY
from meetbot import asana_ops
from meetbot.config import MANAGERS
from meetbot.access import mirror_enabled
from meetbot.db import Db, iso, utcnow
from meetbot.google_api import Google, event_emails, event_start
from meetbot.retry import ApiError
from meetbot.textutil import fmt_dt, short_date, title_key
from meetbot.timeutil import now_dubai

log = logging.getLogger(__name__)
WINDOW = (dt.timedelta(minutes=55), dt.timedelta(minutes=65))
LOOKAHEAD = dt.timedelta(minutes=70)
MAX_ITEMS = 5


class PreDigest:
    def __init__(self, db: Db, google: Google, bot, asana_token: str, workspace: str, health,
                 admin_id: int = 0) -> None:
        self.admin_id = admin_id  # дубль (/copy_on): копия напоминания админу
        self.db = db
        self.google = google
        self.bot = bot
        self.asana_token = asana_token
        self.workspace = workspace
        self.health = health

    async def run(self, now: dt.datetime | None = None) -> None:
        if not (self.google and self.google.configured):
            return
        now = now or utcnow()
        try:
            events = await self.google.events(now, now + LOOKAHEAD)
            await self.health.ok("Google")
        except ApiError as err:
            await self.health.fail("Google", err)
            return
        for ev in events:
            start = event_start(ev)
            if not start or not (WINDOW[0] <= start - now <= WINDOW[1]):
                continue
            key = f"{ev.get('id')}@{iso(start)}"
            if self.db.digest_sent(key):
                continue
            try:
                await self._one(ev, start)
            except ApiError as err:
                await self.health.fail("Asana", err)
                continue  # попробуем в следующем цикле, пока не вышло окно
            self.db.mark_digest(key)

    async def _one(self, ev: dict, start: dt.datetime) -> None:
        title = ev.get("summary") or ""
        series = ev.get("recurringEventId") or ""
        prev = self.db.series_meetings(series, title_key(title) if not series else "", start)
        if not prev and series:
            prev = self.db.series_meetings("", title_key(title), start)
        if not prev:
            return
        last = prev[0]
        attendees = {e for e, _ in event_emails(ev)}
        prev_people = {e for e, _ in self.db.participants(last.id)}
        # Доступ: и участник предстоящей встречи, и участник прошлой (раздел 5).
        recipients = [m for m in MANAGERS if m.email.lower() in attendees and m.email.lower() in prev_people]
        if not recipients:
            return
        items = [a for a in self.db.agreements(last.id) if a.important]
        if not items:
            return
        today = now_dubai().date()
        chosen = []
        async with AsanaClient(self.asana_token) as api:
            for a in items:
                st = (await asana_ops.task_state(api, a.asana_task_gid, today)).status if a.asana_task_gid \
                    else asana_ops.STATUS_NONE
                if a.last_digest_status and a.last_digest_status == st:
                    continue
                chosen.append((a, st))
                if len(chosen) == MAX_ITEMS:
                    break
        if not chosen:
            return
        for mgr in recipients:
            lines = [f"🔔 Через час: <b>{html.escape(title)}</b> ({fmt_dt(start, mgr.extra_tz)})",
                     f"По прошлой встрече {short_date(last.start)} — важное:", ""]
            for a, st in chosen:
                p = ALL_BY_KEY.get(a.assignee_key)
                who = p.name if p else (a.assignee_raw or "—")
                lines.append(f"{asana_ops.STATUS_ICON[st]}: {html.escape(a.text)} · 👤 {html.escape(who)}")
            lines.append(f"\nТранскрипт прошлой встречи: {last.link}")
            await self.bot.send_message(mgr.tg_id, "\n".join(lines), disable_web_page_preview=True)
            log.info("Дайджест перед «%s» отправлен: %s", title, mgr.name)
        if self.admin_id and mirror_enabled(self.db):
            lines[0] = (f"📋 Копия для контроля · ушло: {', '.join(m.name for m in recipients)}\n"
                        f"🔔 Через час: <b>{html.escape(title)}</b> ({fmt_dt(start)})")
            try:
                await self.bot.send_message(self.admin_id, "\n".join(lines), disable_web_page_preview=True)
            except Exception as err:  # noqa: BLE001 — копия не должна ломать рассылку
                log.warning("Копия дайджеста админу не ушла: %s", err)
        for a, st in chosen:
            self.db.update_agreement(a.id, last_digest_status=st, last_digest_at=iso(utcnow()))
