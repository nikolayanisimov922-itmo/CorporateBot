"""Разбор ответов tl;dv в разных возможных форматах и помощники текста."""
from __future__ import annotations

import asyncio
import datetime as dt
import unittest

from meetbot.ai import MeetAI
from meetbot.ingest import normalize_agreement
from meetbot.textutil import add_workdays, extract_json, fmt_dt, title_key
from meetbot.tldv_parse import FormatError, meeting_list, parse_meeting, parse_notes, parse_transcript


class TldvFormats(unittest.TestCase):
    def test_meeting_variants(self):
        m = parse_meeting({"id": "a1", "name": "Планёрка", "happenedAt": "2026-12-21T06:00:00.000Z",
                           "duration": 1800, "url": "https://tldv.io/x",
                           "invitees": [{"name": "Ivan", "email": "IO@ivanogienko.work"}, "as@ivanogienko.work"],
                           "organizer": {"email": "io@ivanogienko.work"},
                           "extraProperties": {"conferenceId": "abc-defg-hij"}})
        self.assertEqual(m.title, "Планёрка")
        self.assertEqual(m.started_at, dt.datetime(2026, 12, 21, 6, tzinfo=dt.timezone.utc))
        self.assertEqual(m.duration_min, 30)
        self.assertEqual(m.conference_id, "abc-defg-hij")
        self.assertEqual([e for e, _ in m.people], ["io@ivanogienko.work", "as@ivanogienko.work"])
        m2 = parse_meeting({"id": 5, "title": "X", "startTime": 1766296800000, "participants": []})
        self.assertEqual(m2.id, "5")
        self.assertEqual(m2.started_at.year, 2025)
        with self.assertRaises(FormatError):
            parse_meeting({"name": "без id"})
        with self.assertRaises(FormatError):
            meeting_list({"weird": 1})
        self.assertEqual(meeting_list({"results": []}), [])

    def test_transcript_variants(self):
        t = parse_transcript({"data": [{"speaker": "Ivan", "text": "Привет всем", "startTime": 65, "endTime": 70},
                                       {"speaker": {"name": "Polina"}, "text": "Да", "startTime": 3725}]})
        self.assertEqual(t.text, "[01:05] Ivan: Привет всем\n[1:02:05] Polina: Да")
        self.assertEqual(t.words, 3)
        self.assertEqual(t.seconds, 3725)
        self.assertEqual(parse_transcript({"data": []}).text, "")
        self.assertEqual(parse_transcript([{"content": "x y", "start": 1000}]).words, 2)
        self.assertEqual(parse_transcript({"transcript": "просто текст"}).text, "просто текст")
        with self.assertRaises(FormatError):
            parse_transcript({"something": 1})

    def test_notes_variants(self):
        self.assertEqual(parse_notes({"markdownContent": "## Итоги\n**Важно** [ссылка](https://x.y)"}),
                         "Итоги\nВажно ссылка")
        self.assertEqual(parse_notes({"content": [{"text": "a"}, {"text": "b"}]}), "a\nb")
        self.assertEqual(parse_notes({}), "")
        self.assertEqual(parse_notes("plain"), "plain")


class TextHelpers(unittest.TestCase):
    def test_title_key(self):
        self.assertEqual(title_key("Планёрка продаж 22.12"), title_key("планерка ПРОДАЖ 15.12.2026"))

    def test_workdays(self):
        self.assertEqual(add_workdays(dt.date(2026, 12, 25), 3), dt.date(2026, 12, 30))  # пт → ср

    def test_fmt_dt_new_york(self):
        t = dt.datetime(2026, 12, 21, 6, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(fmt_dt(t), "21.12.2026, 10:00 (Дубай)")
        self.assertEqual(fmt_dt(t, "America/New_York"), "21.12.2026, 10:00 (Дубай) / 01:00 Нью-Йорк")

    def test_extract_json(self):
        self.assertEqual(extract_json('```json\n[{"a": 1}]\n```'), [{"a": 1}])
        self.assertEqual(extract_json('Вот ответ: {"intent": "tasks"} — готово'), {"intent": "tasks"})
        with self.assertRaises(ValueError):
            extract_json("нет json")

    def test_normalize_agreement(self):
        a = normalize_agreement({"text": " Смета ", "assignee": "Полине", "due": "2026-12-25",
                                 "project_number": "проект 379-02", "important": "true"})
        self.assertEqual((a["assignee_key"], a["due_date"], a["project_number"], a["important"]),
                         ("polina", "2026-12-25", "379-02", True))
        b = normalize_agreement({"text": "x", "assignee": "Ева", "due": "в пятницу"})
        self.assertEqual((b["assignee_key"], b["due_date"]), ("", ""))  # две Евы — выбор кнопками


class FakeResp:
    def __init__(self, text):
        self.content = [type("B", (), {"type": "text", "text": text})()]


class FakeAnswerer:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def _create(self, model=None, **kw):
        self.calls.append((model, kw))
        return FakeResp(self.reply)


class AIWrapper(unittest.TestCase):
    def test_models_and_json(self):
        a = FakeAnswerer('[{"text": "Сделать смету", "assignee": "Полина", "important": true}, {"text": ""}]')
        ai = MeetAI(a)
        items = asyncio.run(ai.extract_agreements("T", dt.datetime(2026, 12, 21), ["Иван"], ["Полина"], "текст"))
        self.assertEqual(len(items), 1)
        self.assertEqual(a.calls[0][0], "claude-sonnet-5-5")
        self.assertIn("2026-12-21 (понедельник)", a.calls[0][1]["system"])
        a2 = FakeAnswerer('{"ids": ["m1", "чужой"], "person": "", "unclear": false}')
        res = asyncio.run(MeetAI(a2).pick_meetings("q", [{"id": "m1", "title": "t", "date": "d", "summary": ""}], 5))
        self.assertEqual(res["ids"], ["m1"])  # неизвестные id отбрасываются
        self.assertEqual(a2.calls[0][0], "claude-haiku-5-5")
        a3 = FakeAnswerer("не json")
        self.assertEqual(asyncio.run(MeetAI(a3).classify("x", []))["intent"], "question")


if __name__ == "__main__":
    unittest.main()


class GoogleErrors(unittest.TestCase):
    def test_enable_link_kept(self):
        from meetbot.google_api import _http_error

        class E(Exception):
            resp = type("R", (), {"status": 403})()

        long = "x" * 400
        err = _http_error(E(f'<HttpError 403 returned "Google Calendar API has not been used in project 123 {long} '
                            f'Enable it by visiting https://console.developers.google.com/apis/api/'
                            f'calendar-json.googleapis.com/overview?project=123 then retry.">'))
        self.assertEqual(err.status, 403)
        self.assertIn("Включить: https://console.developers.google.com/apis/api/calendar-json.googleapis.com/"
                      "overview?project=123", str(err))
