"""Сквозные сценарии бота встреч с подменёнными tl;dv, Google, Asana, Claude и Telegram.

Запуск из корня репозитория:  python -m unittest discover -s meetbot/tests -t .
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiogram.methods import SendDocument

from app import asana_assistant
from meetbot import ingest as ingest_mod
from meetbot.__main__ import build_dispatcher
from meetbot.db import iso, utcnow
from meetbot.digest import PreDigest
from meetbot.handlers import check as check_mod
from meetbot.handlers import tasks as tasks_mod
from meetbot.health import Health
from meetbot.config import MANAGERS
from meetbot.ingest import Ingestor, deliver_backlog
from meetbot.retry import ApiError
from meetbot.tests.helpers import (ALEXANDER, IVAN, NIKOLAY, FakeBot, cb_update, make_config, make_svc,
                                   msg_update)

NOW = utcnow()
IVAN_MAIL, ALEX_MAIL = "io@ivanogienko.work", "AS@ivanogienko.work"
POLINA = "zhikhareva.p@ivanogienko.work"
LONG = " ".join(["слово"] * 40)


def meeting(mid, title, hours_ago, invitees, conf=""):
    return {"id": mid, "name": title, "happenedAt": iso(NOW - dt.timedelta(hours=hours_ago)), "duration": 1800,
            "url": f"https://tldv.io/app/meetings/{mid}", "invitees": [{"email": e, "name": ""} for e in invitees],
            "extraProperties": {"conferenceId": conf}}


def transcript(*lines, seconds=1700):
    return {"data": [{"speaker": who, "text": text, "startTime": i * 10, "endTime": seconds}
                     for i, (who, text) in enumerate(lines)]}


class TldvFactory:
    """tl;dv: список встреч, транскрипты и notes; нет записи → 404 (ещё не готово)."""
    meetings_data: list = []
    transcripts: dict = {}
    notes_store: dict = {}
    fail_list = False
    calls: list = []

    def __init__(self, key, base):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def meetings(self, params=None):
        TldvFactory.calls.append(("meetings", params))
        if TldvFactory.fail_list:
            raise ApiError("tl;dv", 503, "busy")
        data = TldvFactory.meetings_data
        return {"page": 1, "pageSize": 50, "pages": 1, "total": len(data), "results": data}

    @staticmethod
    async def _get(store, mid):
        v = store.get(mid)
        if v is None:
            raise ApiError("tl;dv", 404, "not found")
        return v

    async def transcript(self, mid):
        return await self._get(TldvFactory.transcripts, mid)

    async def notes(self, mid):
        return await self._get(TldvFactory.notes_store, mid)


FakeTldv = TldvFactory


class FakeGoogle:
    configured = True

    def __init__(self):
        self.docs = []
        self.events_list = []

    async def create_doc(self, title, text, folder, emails):
        self.docs.append((title, text, emails))
        return f"https://docs.google.com/document/d/doc{len(self.docs)}/edit", folder

    async def find_event(self, conf, around):
        for ev in self.events_list:
            if (ev.get("conferenceData") or {}).get("conferenceId") == conf:
                return ev
        return None

    async def events(self, start, end):
        return self.events_list


class FakeAI:
    def __init__(self):
        self.extracted = {}
        self.calls = []
        self.pick = None
        self.intent = "question"
        self.edit = {}

    async def summarize(self, title, transcript):
        self.calls.append(("summarize", title))
        return "• Сводка от бота"

    async def extract_agreements(self, title, start, participants, people, transcript):
        self.calls.append(("extract", title))
        return self.extracted.get(title, [])

    async def classify(self, text, history, one_meeting=False):
        return {"intent": self.intent}

    async def pick_meetings(self, request, candidates, limit, history=None):
        self.calls.append(("pick", [c["id"] for c in candidates]))
        if self.pick is not None:
            return self.pick
        return {"ids": [c["id"] for c in candidates][:limit], "person": "", "unclear": False}

    async def answer(self, question, meetings, history, lang):
        self.calls.append(("answer", [m["title"] for m in meetings], [m["transcript"][:30] for m in meetings]))
        return f"Ответ по: {', '.join(m['title'] + ' ' + m['date'] for m in meetings)}"

    async def parse_edit(self, text, current, today):
        return self.edit


class FakeAsana:
    """Asana: пользователи, проекты, задачи. write создаёт задачу и запоминает её."""
    tasks: dict = {}
    created: list = []
    projects = [
        {"gid": "pr379", "name": "379-02 Villa Palm, Mr X"},
        {"gid": "pr380a", "name": "380-02 Lake House"},
        {"gid": "pr380b", "name": "380-03 Lake House FF&E"},
    ]
    users = [{"gid": "u_polina", "name": "Polina Zhikhareva", "email": POLINA},
             {"gid": "u_ayana", "name": "Ayana Mukanova", "email": "mukanova.a@ivanogienko.work"}]

    def __init__(self, token, concurrency=6):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_all(self, path, params):
        if path == "/users":
            return self.users
        if path == "/projects":
            return self.projects
        raise AssertionError(path)

    async def get_one(self, path, params):
        gid = path.rsplit("/", 1)[-1]
        if gid not in FakeAsana.tasks:
            from app.asana_client import AsanaError
            raise AsanaError(f"{path}: HTTP 404: not found")
        return FakeAsana.tasks[gid]

    async def write(self, method, path, data):
        gid = f"task{len(FakeAsana.created) + 1}"
        FakeAsana.created.append(data)
        FakeAsana.tasks[gid] = {"completed": False, "due_on": data.get("due_on"), "assignee": {"name": "x"}}
        return {"gid": gid}


class Base(unittest.TestCase):
    def setUp(self):
        FakeTldv.meetings_data = []
        FakeTldv.transcripts = {}
        FakeTldv.notes_store = {}
        FakeTldv.fail_list = False
        FakeTldv.calls = []
        FakeAsana.tasks = {}
        FakeAsana.created = []
        asana_assistant.drop_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(tldv_api_key="k")
        self.ai = FakeAI()
        self.google = FakeGoogle()
        self.corp = FakeBot()
        self.svc = make_svc(self.config, ai=self.ai, google=self.google, corporate_bot=self.corp)
        self.bot = FakeBot()
        self.ing = Ingestor(self.config, self.svc.db, self.bot, self.svc.health, self.google, self.ai,
                            tldv_factory=TldvFactory)
        self.dp = build_dispatcher(self.config, self.svc)
        self.patches = [mock.patch.object(ingest_mod, "SAMPLES_DIR", Path(self.tmp.name)),
                        mock.patch.object(tasks_mod, "AsanaClient", FakeAsana),
                        mock.patch.object(check_mod, "AsanaClient", FakeAsana),
                        mock.patch("meetbot.digest.AsanaClient", FakeAsana)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def cycle(self):
        asyncio.run(self.ing.run_cycle())

    def feed(self, uid, text=None, cb=None):
        self.bot.sent.clear()
        upd = cb_update(uid, cb) if cb else msg_update(uid, text)
        asyncio.run(self.dp.feed_update(self.bot, upd))
        return self.bot.all_text()

    def standard_meetings(self):
        """m1: Иван + Полина (с notes). m2: только Александр. m3: пустая. m4: без руководителей."""
        FakeTldv.meetings_data = [
            meeting("m1", "Планёрка продаж", 2, [IVAN_MAIL, POLINA], conf="aaa-bbbb-ccc"),
            meeting("m2", "Финансы с Александром", 3, [ALEX_MAIL]),
            meeting("m3", "Пустая", 2, [IVAN_MAIL]),
            meeting("m4", "Чужая встреча", 2, [POLINA]),
        ]
        FakeTldv.transcripts = {
            "m1": transcript(("Ivan", "Полина, подготовь смету по 379-02 до пятницы. " + LONG),
                             ("Polina", "Хорошо, сделаю. " + LONG)),
            "m2": transcript(("Aleksandr", "Секретный бюджет на 2027 год. " + LONG)),
            "m3": transcript(("Ivan", "Алло?"), seconds=20),
            "m4": transcript(("Polina", LONG)),
        }
        FakeTldv.notes_store = {"m1": {"markdownContent": "## Итоги\n**Смета** по 379-02 до пятницы"},
                                "m2": {"markdownContent": "Бюджет 2027"}, "m4": {"markdownContent": "x"}}
        self.ai.extracted = {
            "Планёрка продаж": [
                {"text": "Подготовить смету по 379-02", "assignee": "Полина", "due": "2030-01-10",
                 "project_number": "379-02", "important": True},
                {"text": "Обновить презентацию", "assignee": "Ольга", "due": "", "important": False},
            ],
            "Финансы с Александром": [
                {"text": "Утвердить бюджет", "assignee": "Саша", "due": "2020-01-01", "important": True}],
        }


class IngestTests(Base):
    def test_send_rules(self):
        self.standard_meetings()
        self.cycle()
        to_ivan = self.bot.texts(IVAN)
        to_alex = self.bot.texts(ALEXANDER)
        self.assertEqual(len(to_ivan), 1)
        self.assertEqual(len(to_alex), 1)
        self.assertIn("🎧 Планёрка продаж", to_ivan[0])
        self.assertIn("Нью-Йорк", to_ivan[0])            # Ивану — время и по Нью-Йорку
        self.assertNotIn("Нью-Йорк", to_alex[0])
        self.assertIn("Иван, Полина", to_ivan[0])         # имена из справочника
        self.assertIn("Смета по 379-02", to_ivan[0])      # summary из notes без Markdown
        self.assertRegex(to_ivan[0].rstrip(), r"docs\.google\.com/document/d/doc\d/edit$")
        self.assertIn("Финансы", to_alex[0])
        self.assertNotIn("Финансы", to_ivan[0])
        st = {m: self.svc.db.meeting(m).status for m in ("m1", "m2", "m3", "m4")}
        self.assertEqual(st, {"m1": "sent", "m2": "sent", "m3": "skipped", "m4": "skipped"})
        # Документ доступен руководителям-участникам
        doc = next(d for d in self.google.docs if d[0].startswith("Планёрка продаж — "))
        self.assertEqual(doc[2], [IVAN_MAIL])
        self.assertIn("ТРАНСКРИПТ", doc[1])
        self.assertEqual(len(self.google.docs), 2)  # пустая и чужая встречи — без документа

    def test_no_double_send_and_agreements(self):
        self.standard_meetings()
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.bot.texts(IVAN)), 1)
        agrs = self.svc.db.agreements("m1")
        self.assertEqual([(a.text, a.assignee_key, a.project_number, a.important) for a in agrs],
                         [("Подготовить смету по 379-02", "polina", "379-02", 1),
                          ("Обновить презентацию", "olga", "", 0)])
        self.assertEqual(sorted(c for c in self.ai.calls if c[0] == "extract"),
                         [("extract", "Планёрка продаж"), ("extract", "Финансы с Александром")])

    def test_sample_sent_to_admin_once_without_personal_data(self):
        self.standard_meetings()
        self.cycle()
        docs = [m for m in self.bot.sent if isinstance(m, SendDocument)]
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].chat_id, NIKOLAY)
        body = docs[0].document.data.decode()
        for secret in ("Полина", "смету", "io@", "Планёрка"):
            self.assertNotIn(secret, body)
        self.cycle()
        self.assertEqual(len([m for m in self.bot.sent if isinstance(m, SendDocument)]), 1)

    def test_admin_gets_no_meeting_content(self):
        self.standard_meetings()
        self.cycle()
        self.assertEqual(self.bot.texts(NIKOLAY), [])

    def test_admin_copies_on_off(self):
        """Копии Николаю: по одной на встречу Ивана/Александра, чужие и пустые — нет; /copy_off выключает."""
        self.assertIn("/copy_on", self.feed(NIKOLAY, "/start"))
        self.assertIn("Режим дубля включён", self.feed(NIKOLAY, "/copy_on"))
        self.standard_meetings()
        FakeTldv.meetings_data.append(meeting("m10", "Общая", 2, [IVAN_MAIL, ALEX_MAIL]))
        FakeTldv.transcripts["m10"] = transcript(("Ivan", LONG))
        FakeTldv.notes_store = {k: {"markdownContent": "итоги " + k} for k in ("m1", "m2", "m10")}
        self.bot.sent.clear()
        self.cycle()
        self.cycle()
        copies = [t for t in self.bot.texts(NIKOLAY) if t.startswith("📋 Копия")]
        self.assertEqual(len(copies), 3)  # m1, m2, m10 — без пустой m3 и чужой m4
        both = [t for t in copies if "Общая" in t]
        self.assertEqual(len(both), 1)
        self.assertIn("ушло: Иван, Александр", both[0])
        self.assertNotIn("Нью-Йорк", both[0])
        ivan = [t for t in self.bot.texts(IVAN) if "Планёрка продаж" in t][0]
        mine = [t for t in copies if "Планёрка продаж" in t][0]
        self.assertEqual(mine.split("\n\n", 1)[1].split("\n")[2:], ivan.split("\n")[2:])  # то же, кроме времени
        self.assertEqual(len(self.bot.texts(IVAN)), 2)  # Ивану как раньше: m1 и m10
        self.cycle()
        self.assertEqual(len([t for t in self.bot.texts(NIKOLAY) if t.startswith("📋 Копия")]), 3)  # без повторов
        self.assertIn("включены", self.feed(NIKOLAY, "/status"))
        self.assertIn("Режим дубля выключен", self.feed(NIKOLAY, "/copy_off"))
        FakeTldv.meetings_data.append(meeting("m11", "После выключения", 1, [IVAN_MAIL]))
        FakeTldv.transcripts["m11"] = transcript(("Ivan", LONG))
        FakeTldv.notes_store["m11"] = {"markdownContent": "x"}
        self.bot.sent.clear()
        self.cycle()
        self.assertEqual(self.bot.texts(NIKOLAY), [])
        self.assertEqual(len(self.bot.texts(IVAN)), 1)

    def test_copy_commands_only_for_admin(self):
        self.feed(IVAN, "/copy_on")
        self.assertFalse(self.svc.db.get_state("admin_copy"))

    def test_waits_for_notes_then_ai_summary(self):
        FakeTldv.meetings_data = [meeting("m5", "Без notes", 1, [ALEX_MAIL])]
        FakeTldv.transcripts = {"m5": transcript(("A", LONG))}
        self.cycle()
        self.assertEqual(self.svc.db.meeting("m5").status, "waiting_notes")
        self.assertEqual(self.bot.texts(ALEXANDER), [])
        with mock.patch.object(ingest_mod, "utcnow", lambda: NOW + dt.timedelta(hours=4)):
            self.cycle()
        out = self.bot.texts(ALEXANDER)
        self.assertEqual(len(out), 1)
        self.assertIn("summary tl;dv не пришло", out[0])
        self.assertIn("Сводка от бота", out[0])

    def test_transcript_not_ready_then_ready(self):
        FakeTldv.meetings_data = [meeting("m6", "Ещё пишется", 0.2, [IVAN_MAIL])]
        self.cycle()
        self.assertEqual(self.svc.db.meeting("m6").status, "new")
        FakeTldv.transcripts = {"m6": transcript(("I", LONG))}
        FakeTldv.notes_store = {"m6": {"markdownContent": "ok"}}
        self.cycle()
        self.assertEqual(self.svc.db.meeting("m6").status, "sent")

    def test_participants_from_calendar_when_invitees_empty(self):
        FakeTldv.meetings_data = [meeting("m7", "Серия", 2, [], conf="xyz-1")]
        FakeTldv.transcripts = {"m7": transcript(("A", LONG))}
        FakeTldv.notes_store = {"m7": {"markdownContent": "ok"}}
        self.google.events_list = [{"id": "ev1", "recurringEventId": "ser1", "conferenceData": {"conferenceId": "xyz-1"},
                                    "attendees": [{"email": ALEX_MAIL}, {"email": POLINA}]}]
        self.cycle()
        m = self.svc.db.meeting("m7")
        self.assertEqual((m.status, m.series_id, m.calendar_event_id), ("sent", "ser1", "ev1"))
        self.assertEqual(len(self.bot.texts(ALEXANDER)), 1)

    def test_without_google_link_to_tldv(self):
        self.google.configured = False
        FakeTldv.meetings_data = [meeting("m8", "Без Google", 2, [IVAN_MAIL])]
        FakeTldv.transcripts = {"m8": transcript(("A", LONG))}
        FakeTldv.notes_store = {"m8": {"markdownContent": "ok"}}
        self.cycle()
        self.assertIn("https://tldv.io/app/meetings/m8", self.bot.texts(IVAN)[0])

    def test_manager_did_not_press_start(self):
        self.standard_meetings()
        self.bot.forbidden.add(IVAN)
        self.cycle()
        self.cycle()
        m = self.svc.db.meeting("m1")
        self.assertEqual((m.status, m.note), ("sent", "ждёт /start: Иван"))  # не теряется и не ошибка
        self.assertEqual(self.bot.texts(IVAN), [])
        alerts = [a for a in self.svc.health.alerts if "/start" in a]
        self.assertEqual(len(alerts), 1)
        self.bot.forbidden.clear()
        n = asyncio.run(deliver_backlog(self.svc.db, self.bot, MANAGERS[0]))
        self.assertGreaterEqual(n, 1)
        self.assertTrue(self.bot.texts(IVAN))
        self.assertEqual(asyncio.run(deliver_backlog(self.svc.db, self.bot, MANAGERS[0])), 0)  # без повторов

    def test_chat_not_found_does_not_block_others(self):
        """22.12: Александр не открывал бота → «chat not found». Иван получает, встреча не в ошибке."""
        FakeTldv.meetings_data = [meeting("m20", "Общая", 2, [IVAN_MAIL, ALEX_MAIL])]
        FakeTldv.transcripts = {"m20": transcript(("A", LONG))}
        FakeTldv.notes_store = {"m20": {"markdownContent": "итоги"}}
        self.bot.not_found.add(ALEXANDER)
        self.cycle()
        self.cycle()
        m = self.svc.db.meeting("m20")
        self.assertEqual((m.status, m.note), ("sent", "ждёт /start: Александр"))
        self.assertEqual(len(self.bot.texts(IVAN)), 1)
        self.assertFalse([a for a in self.svc.health.alerts if "не удалось обработать" in a])
        self.bot.not_found.clear()
        self.assertEqual(asyncio.run(deliver_backlog(self.svc.db, self.bot, MANAGERS[1])), 1)
        self.assertIn("итоги", self.bot.texts(ALEXANDER)[0])
        self.assertEqual(len(self.bot.texts(IVAN)), 1)

    def test_old_chat_not_found_error_released(self):
        self.svc.db.add_meeting("old", title="X", status="error", summary="s",
                                note="Telegram server says - Bad Request: chat not found")
        self.cycle()
        self.assertEqual(self.svc.db.meeting("old").status, "sent")

    def test_long_summary_keeps_link(self):
        FakeTldv.meetings_data = [meeting("m9", "Длинная", 2, [IVAN_MAIL])]
        FakeTldv.transcripts = {"m9": transcript(("A", LONG))}
        FakeTldv.notes_store = {"m9": {"markdownContent": "😀 очень длинно " * 800}}
        self.cycle()
        text = self.bot.texts(IVAN)[0]
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(text.rstrip().endswith("/edit"))


class HealthTests(unittest.TestCase):
    def test_alert_after_three_cycles_and_recovery_once(self):
        from meetbot.db import Db

        sent = []

        async def notify(t):
            sent.append(t)

        h = Health(Db(":memory:"), notify)

        async def run():
            for _ in range(5):
                await h.fail("tl;dv", "HTTP 503")
            await h.ok("tl;dv")
            await h.ok("tl;dv")

        asyncio.run(run())
        self.assertEqual(len(sent), 2)
        self.assertIn("3 цикла подряд", sent[0])
        self.assertIn("снова работает", sent[1])


class AccessTests(Base):
    """Александр не получает ни строчки из встречи, где был только Иван (раздел 5)."""

    def test_alexander_cannot_reach_ivan_meeting(self):
        self.standard_meetings()
        self.cycle()
        aid = self.svc.db.agreements("m1")[0].id
        for data in ("t:m:m1", "c:m:m1", "q:m:m1", f"t:ok:{aid}", f"t:ed:{aid}", f"t:sk:{aid}",
                     f"t:pa:{aid}:polina", "t:all:m1", "c:t:m1", "c:r:m1", "c:rc:m1"):
            out = self.feed(ALEXANDER, cb=data)
            for secret in ("Планёрка", "смету", "Смета", "презентац"):
                self.assertNotIn(secret, out, data)
        self.assertEqual(FakeAsana.created, [])
        self.assertEqual(self.corp.sent, [])

    def test_question_sees_only_own_meetings(self):
        self.standard_meetings()
        self.cycle()
        out = self.feed(ALEXANDER, "что решили по смете?")
        picks = [c for c in self.ai.calls if c[0] == "pick"]
        self.assertEqual(picks[-1][1], ["m2"])
        answered = [c for c in self.ai.calls if c[0] == "answer"][-1]
        self.assertEqual(answered[1], ["Финансы с Александром"])
        self.assertNotIn("Планёрка", out)

    def test_ai_cannot_smuggle_foreign_meeting_id(self):
        self.standard_meetings()
        self.cycle()
        self.ai.pick = {"ids": ["m1"], "person": "", "unclear": False}  # ИИ «подсунул» чужую встречу
        out = self.feed(ALEXANDER, "что решили по смете?")
        self.assertNotIn("Планёрка", out)
        self.assertIn("не обсуждали", out)

    def test_recent_and_picker(self):
        self.standard_meetings()
        self.cycle()
        out = self.feed(ALEXANDER, "🗓 Последние встречи")
        self.assertIn("Финансы", out)
        self.assertNotIn("Планёрка", out)
        self.feed(IVAN, "✅ Проверить договорённости")
        buttons = [b.text for m in self.bot.sent for row in (m.reply_markup.inline_keyboard if getattr(m, "reply_markup", None) else [])
                   for b in row]
        self.assertTrue(any("Планёрка продаж" in b for b in buttons))
        self.assertTrue(any("Эта неделя" in b for b in buttons) or any("Прошлая" in b for b in buttons))
        self.assertFalse(any("Финансы" in b for b in buttons))


class TaskTests(Base):
    def setUp(self):
        super().setUp()
        self.standard_meetings()
        self.cycle()
        self.a1, self.a2 = self.svc.db.agreements("m1")

    def test_proposals_and_create_once(self):
        out = self.feed(IVAN, cb="t:m:m1")
        self.assertIn("Подготовить смету по 379-02", out)
        self.assertIn("«379-02 Villa Palm, Mr X»", out)
        self.assertIn("личный проект Полины", out)
        self.assertIn("+3 рабочих дня", out)  # у второй срок не прозвучал
        self.assertEqual(FakeAsana.created, [])  # ничего без кнопки
        self.feed(IVAN, cb=f"t:ok:{self.a1.id}")
        self.feed(IVAN, cb=f"t:ok:{self.a1.id}")   # повторное нажатие
        self.assertEqual(len(FakeAsana.created), 1)
        t = FakeAsana.created[0]
        self.assertEqual(t["assignee"], "u_polina")
        self.assertEqual(t["due_on"], "2030-01-10")
        self.assertEqual(t["projects"], ["pr379", "1216747195905674"])
        self.assertIn("Поручил: Иван", t["notes"])
        self.assertIn("docs.google.com", t["notes"])
        self.assertEqual(self.svc.db.agreement(self.a1.id).asana_task_gid, "task1")

    def test_assignee_not_in_asana_and_no_personal_project(self):
        self.feed(IVAN, cb="t:m:m1")
        out = self.feed(IVAN, cb=f"t:ok:{self.a2.id}")
        self.assertIn("Куда поставить", out)  # у Ольги нет личного проекта и нет номера
        self.feed(IVAN, cb=f"t:pp:{self.a2.id}:0")
        out = self.feed(IVAN, cb=f"t:ok:{self.a2.id}")
        self.assertIn("не найден", out)  # Ольги нет в подменённой Asana
        self.assertEqual(FakeAsana.created, [])

    def test_edit_by_text(self):
        self.feed(IVAN, cb="t:m:m1")
        self.feed(IVAN, cb=f"t:ed:{self.a2.id}")
        self.ai.edit = {"assignee": "Аяна", "due": "2030-02-01", "project_number": "380"}
        out = self.feed(IVAN, "поставь Аяне, срок 1 февраля, проект 380")
        self.assertIn("👤 Аяна", out)
        self.assertIn("01.02.2030", out)
        self.feed(IVAN, cb=f"t:ok:{self.a2.id}")
        self.assertEqual(self.bot.buttons(), ["380-02 Lake House", "380-03 Lake House FF&E"])  # выбор по основе «380»
        self.feed(IVAN, cb=f"t:pp:{self.a2.id}:1")
        self.feed(IVAN, cb=f"t:ok:{self.a2.id}")
        self.assertEqual(FakeAsana.created[-1]["projects"], ["pr380b", "1216756685383983"])
        self.assertEqual(FakeAsana.created[-1]["assignee"], "u_ayana")

    def test_create_all_and_text_entry(self):
        self.ai.intent = "tasks"
        self.ai.pick = {"ids": ["m1"], "person": "Полина", "unclear": False}
        out = self.feed(IVAN, "Поставь Полине задачи по последней планёрке")
        self.assertIn("Подготовить смету", out)
        self.assertNotIn("Обновить презентацию", out)  # только договорённости Полины
        self.feed(IVAN, cb="t:all:m1")
        self.assertEqual(len(FakeAsana.created), 1)
        out = self.feed(IVAN, cb="t:m:m1")
        self.assertIn("Уже в Asana", out)

    def test_cancel(self):
        self.feed(IVAN, cb="t:m:m1")
        out = self.feed(IVAN, cb="t:x")
        self.assertIn("Отменено", out)
        self.assertEqual(FakeAsana.created, [])


class CheckTests(Base):
    def setUp(self):
        super().setUp()
        self.standard_meetings()
        self.cycle()

    def test_report_statuses_and_reminders(self):
        a1, a2 = self.svc.db.agreements("m1")
        self.svc.db.set_task_gid_if_empty(a1.id, "tLate")
        FakeAsana.tasks["tLate"] = {"completed": False, "due_on": "2020-01-01", "assignee": {"name": "Polina"}}
        out = self.feed(IVAN, cb="c:m:m1")
        self.assertIn("⚠️ Просрочено: Подготовить смету", out)
        self.assertIn("⚪ Без задачи: Обновить презентацию", out)
        self.assertIn("⏰ Напомнить исполнителям", self.bot.buttons())
        self.assertIn("📝 Поставить задачи по договорённостям без задачи", self.bot.buttons())
        out = self.feed(IVAN, cb="c:r:m1")
        self.assertIn("Полина", out)
        self.assertEqual(self.corp.sent, [])  # без подтверждения не шлём
        self.feed(IVAN, cb="c:rc:m1")
        self.assertEqual(len(self.corp.sent), 1)
        self.assertEqual(self.corp.sent[0].chat_id, 9215182426)
        self.assertIn("Напоминание от Иван", self.corp.sent[0].text)

    def test_reminder_employee_without_start(self):
        a1, _ = self.svc.db.agreements("m1")
        self.svc.db.set_task_gid_if_empty(a1.id, "tLate")
        FakeAsana.tasks["tLate"] = {"completed": False, "due_on": "2020-01-01"}
        self.corp.forbidden.add(9215182426)
        out = self.feed(IVAN, cb="c:rc:m1")
        self.assertIn("не нажимал(а) /start в корпоративном боте", out)

    def test_done_task(self):
        a1, _ = self.svc.db.agreements("m1")
        self.svc.db.set_task_gid_if_empty(a1.id, "tDone")
        FakeAsana.tasks["tDone"] = {"completed": True, "due_on": "2020-01-01"}
        out = self.feed(IVAN, cb="c:m:m1")
        self.assertIn("✅ Выполнено: Подготовить смету", out)
        self.assertNotIn("⏰ Напомнить исполнителям", self.bot.buttons())


class QATests(Base):
    def setUp(self):
        super().setUp()
        self.standard_meetings()
        self.cycle()

    def test_one_meeting_mode_and_end(self):
        self.feed(IVAN, cb="q:m:m1")
        out = self.feed(IVAN, "кто делает смету?")
        self.assertIn("Ответ по: Планёрка продаж", out)
        self.assertEqual([c for c in self.ai.calls if c[0] == "pick"], [])  # в режиме встречи — без поиска
        self.feed(IVAN, cb="q:end")
        self.feed(IVAN, "а что ещё?")
        self.assertTrue(any(c[0] == "pick" for c in self.ai.calls))

    def test_one_meeting_mode_times_out(self):
        self.feed(IVAN, cb="q:m:m1")
        mid, _ = self.svc.qa_mode[IVAN]
        self.svc.qa_mode[IVAN] = (mid, utcnow() - dt.timedelta(minutes=31))
        self.feed(IVAN, "вопрос")
        self.assertNotIn(IVAN, self.svc.qa_mode)

    def test_english_question(self):
        out = self.feed(IVAN, "what did we decide?")
        self.assertIn("Searching", out)


class MirrorTests(Base):
    """Дубль Николая (/copy_on): то же меню, встречи обоих, но без задач в Asana и напоминаний."""

    def setUp(self):
        super().setUp()
        self.standard_meetings()
        self.cycle()
        self.feed(NIKOLAY, "/copy_on")

    def test_menu_and_meetings_of_both(self):
        out = self.feed(NIKOLAY, "/start")
        self.assertIn("Здравствуйте, Николай", out)
        self.assertIn("тестовый дубль", out)
        out = self.feed(NIKOLAY, "🗓 Последние встречи")
        self.assertIn("Планёрка продаж", out)
        self.assertIn("Финансы с Александром", out)
        self.assertEqual(out.count("Планёрка продаж"), 1)
        self.assertNotIn("Чужая встреча", out)  # без руководителей — не видна и дублю

    def test_both_managers_meeting_listed_once(self):
        FakeTldv.meetings_data.append(meeting("m10", "Общая", 2, [IVAN_MAIL, ALEX_MAIL]))
        FakeTldv.transcripts["m10"] = transcript(("Ivan", LONG))
        FakeTldv.notes_store = {"m10": {"markdownContent": "итоги"}}
        self.cycle()
        out = self.feed(NIKOLAY, "🗓 Последние встречи")
        self.assertEqual(out.count("Общая"), 1)

    def test_tasks_not_created(self):
        a1, _ = self.svc.db.agreements("m1")
        out = self.feed(NIKOLAY, cb="t:m:m1")
        self.assertIn("Подготовить смету по 379-02", out)
        out = self.feed(NIKOLAY, cb=f"t:ok:{a1.id}")
        self.assertIn("в Asana НЕ поставлено", out)
        out = self.feed(NIKOLAY, cb="t:all:m1")
        self.assertIn("Тестовый режим", out)
        self.assertEqual(FakeAsana.created, [])
        self.assertEqual(self.svc.db.agreements("m1")[0].asana_task_gid, "")  # Ивану кнопка доступна как раньше
        self.feed(IVAN, cb=f"t:ok:{a1.id}")
        self.assertEqual(len(FakeAsana.created), 1)

    def test_reminders_not_sent(self):
        a1, _ = self.svc.db.agreements("m1")
        self.svc.db.set_task_gid_if_empty(a1.id, "tLate")
        FakeAsana.tasks["tLate"] = {"completed": False, "due_on": "2020-01-01", "assignee": {"name": "Polina"}}
        out = self.feed(NIKOLAY, cb="c:m:m1")
        self.assertIn("⚠️ Просрочено: Подготовить смету", out)
        self.assertIn("Полина", self.feed(NIKOLAY, cb="c:r:m1"))
        out = self.feed(NIKOLAY, cb="c:rc:m1")
        self.assertIn("сотрудникам НЕ отправлено", out)
        self.assertEqual(self.corp.sent, [])

    def test_question(self):
        out = self.feed(NIKOLAY, "что решили по смете?")
        picks = [c for c in self.ai.calls if c[0] == "pick"]
        self.assertEqual(sorted(picks[-1][1]), ["m1", "m2"])
        self.assertTrue(out)

    def test_off_returns_admin_only(self):
        self.feed(NIKOLAY, "/copy_off")
        out = self.feed(NIKOLAY, "/start")
        self.assertIn("сообщения об ошибках", out)
        self.assertNotIn("Здравствуйте", out)
        self.assertEqual(self.feed(NIKOLAY, "🗓 Последние встречи"), "")
        self.assertEqual(self.feed(NIKOLAY, cb="t:m:m1"), "")

    def test_digest_copy(self):
        self.svc.db.update_meeting("m1", series_id="ser9")
        start = NOW + dt.timedelta(minutes=60)
        self.google.events_list = [{"id": "evX", "recurringEventId": "ser9", "summary": "Планёрка продаж",
                                    "start": {"dateTime": start.isoformat()},
                                    "attendees": [{"email": IVAN_MAIL}, {"email": POLINA}]}]
        dig = PreDigest(self.svc.db, self.google, self.bot, "t", "ws", self.svc.health, admin_id=NIKOLAY)
        self.bot.sent.clear()
        asyncio.run(dig.run(NOW))
        self.assertEqual(len(self.bot.texts(IVAN)), 1)
        mine = self.bot.texts(NIKOLAY)
        self.assertEqual(len(mine), 1)
        self.assertIn("ушло: Иван", mine[0])
        self.assertIn("Подготовить смету", mine[0])
        self.assertNotIn("Нью-Йорк", mine[0])


EVA = 237635470


class SubscriberTests(Base):
    """Ева получает копию только «Планерки отдел разработки» и «Планерки отдел дизайна»."""

    def meetings(self):
        FakeTldv.meetings_data = [
            meeting("d1", "Планерка отдел разработки", 2, [IVAN_MAIL, "muhitdinova.e@ivanogienko.work"]),
            meeting("d2", "Планёрка отдел дизайна 26.12", 2, [IVAN_MAIL]),
            meeting("d3", "Планерка маркетинг", 2, [IVAN_MAIL, "muhitdinova.e@ivanogienko.work"]),
        ]
        FakeTldv.transcripts = {k: transcript(("Ivan", LONG)) for k in ("d1", "d2", "d3")}
        FakeTldv.notes_store = {k: {"markdownContent": "итоги " + k} for k in ("d1", "d2", "d3")}

    def test_only_two_series(self):
        self.meetings()
        self.cycle()
        self.cycle()
        eva = self.bot.texts(EVA)
        self.assertEqual(len(eva), 2)
        self.assertTrue(any("итоги d1" in t and "docs.google.com" in t for t in eva))
        self.assertTrue(any("итоги d2" in t for t in eva))
        self.assertFalse(any("итоги d3" in t for t in eva))
        self.assertEqual(len(self.bot.texts(IVAN)), 3)  # Ивану как раньше
        shared = {title.split(" — ")[0]: emails for title, _, emails in self.google.docs}
        self.assertIn("muhitdinova.e@ivanogienko.work", shared["Планерка отдел разработки"])
        self.assertNotIn("muhitdinova.e@ivanogienko.work", shared["Планерка маркетинг"])
        self.cycle()
        self.assertEqual(len(self.bot.texts(EVA)), 2)  # без повторов

    def test_not_started_then_backlog(self):
        self.meetings()
        self.bot.not_found.add(EVA)
        self.cycle()
        self.cycle()
        self.assertEqual(self.svc.db.meeting("d1").status, "sent")
        self.assertEqual(len([a for a in self.svc.health.alerts if "Ева" in a and "/start" in a]), 1)
        self.bot.not_found.clear()
        out = self.feed(EVA, "/start")
        self.assertIn("Здравствуйте, Ева", out)
        self.assertEqual(len([t for t in self.bot.texts(EVA) if "итоги" in t]), 2)
        self.feed(EVA, "/start")
        self.assertEqual([t for t in self.bot.texts(EVA) if "итоги" in t], [])  # повторно не шлём

    def test_no_menu_for_eva(self):
        self.meetings()
        self.cycle()
        for text in ("🗓 Последние встречи", "что решили на планерке?", "/status", "/copy_on"):
            self.assertEqual(self.feed(EVA, text), "", text)
        self.assertEqual(self.feed(EVA, cb="t:m:d1"), "")
        self.assertFalse(self.svc.db.get_state("admin_copy"))

    def test_admin_copy_mentions_eva(self):
        self.feed(NIKOLAY, "/copy_on")
        self.meetings()
        self.cycle()
        copy = [t for t in self.bot.texts(NIKOLAY) if t.startswith("📋") and "итоги d1" in t]
        self.assertEqual(len(copy), 1)
        self.assertIn("ушло: Иван, Ева", copy[0])

    def test_status_lists_subscribers(self):
        self.assertIn("Ева — 237635470", self.feed(NIKOLAY, "/status"))


class DigestTests(Base):
    def test_digest_before_recurring_meeting(self):
        self.standard_meetings()
        self.cycle()
        self.svc.db.update_meeting("m1", series_id="ser9")
        start = NOW + dt.timedelta(minutes=60)
        self.google.events_list = [{"id": "evX", "recurringEventId": "ser9", "summary": "Планёрка продаж",
                                    "start": {"dateTime": start.isoformat()},
                                    "attendees": [{"email": IVAN_MAIL}, {"email": POLINA}]}]
        dig = PreDigest(self.svc.db, self.google, self.bot, "t", "ws", self.svc.health)
        self.bot.sent.clear()
        asyncio.run(dig.run(NOW))
        out = self.bot.texts(IVAN)
        self.assertEqual(len(out), 1)
        self.assertIn("Через час: <b>Планёрка продаж</b>", out[0])
        self.assertIn("Подготовить смету", out[0])
        self.assertNotIn("презентацию", out[0])  # не важная
        asyncio.run(dig.run(NOW))                 # то же событие — второй раз не шлём
        self.assertEqual(len(self.bot.texts(IVAN)), 1)
        # Следующее событие серии, статус не изменился — дайджест не нужен
        self.google.events_list[0]["id"] = "evY"
        asyncio.run(dig.run(NOW))
        self.assertEqual(len(self.bot.texts(IVAN)), 1)
        self.assertEqual(self.bot.texts(ALEXANDER), [])

    def test_no_digest_for_non_participant(self):
        self.standard_meetings()
        self.cycle()
        start = NOW + dt.timedelta(minutes=60)
        self.google.events_list = [{"id": "evZ", "summary": "Планёрка продаж 22.12",
                                    "start": {"dateTime": start.isoformat()}, "attendees": [{"email": ALEX_MAIL}]}]
        dig = PreDigest(self.svc.db, self.google, self.bot, "t", "ws", self.svc.health)
        self.bot.sent.clear()
        asyncio.run(dig.run(NOW))
        self.assertEqual(self.bot.texts(ALEXANDER), [])  # Александр не был на прошлой встрече


class BillingTests(unittest.TestCase):
    def test_meetbot_spending_counted_in_corporate_balance(self):
        from app import billing as corp
        from meetbot.billing import MeetBilling

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "meetbot_billing.json"
            usage = type("U", (), {"input_tokens": 1_000_000, "output_tokens": 0})()
            mb = MeetBilling(path=ledger)
            asyncio.run(mb.record_usage("claude-sonnet-5-5", usage))
            spent = json.loads(ledger.read_text())["entries"][0]["usd"]
            self.assertGreater(spent, 0)
            self.assertAlmostEqual(corp.meetbot_spent_since(None, ledger), spent)
            self.assertEqual(corp.meetbot_spent_since("2999-01-01T00:00:00", ledger), 0)
            self.assertEqual(corp.meetbot_spent_since(None, Path(tmp) / "missing.json"), 0)
            with mock.patch.object(corp, "MEETBOT_LEDGER", ledger), \
                    mock.patch.object(corp, "BILLING_FILE", Path(tmp) / "billing.json"):
                bm = corp.BillingMonitor()
                bm._state.update(balance_usd=10.0, spent_usd=1.0, set_at="2000-01-01T00:00:00")
                self.assertAlmostEqual(bm.remaining_usd, 10 - 1 - spent)
                self.assertIn("из них бот встреч", bm.status_text())


if __name__ == "__main__":
    unittest.main()
