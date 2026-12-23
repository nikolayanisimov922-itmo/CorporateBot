"""Разбор по образцу первой настоящей встречи tl;dv (22.12.2026, личные данные заменены)."""
from __future__ import annotations

import datetime as dt
import unittest

from meetbot.db import Db
from meetbot.sample import Sanitizer
from meetbot.tldv_parse import parse_js_date, parse_meeting, parse_notes, parse_transcript

REAL_MEETING = {
    "id": "6b2a902af9c20b0013c40ac7",
    "name": "Проверка чертежей",
    "happenedAt": "Tue Dec 22 2026 12:00:12 GMT+0000 (Coordinated Universal Time)",
    "duration": 1757,
    "invitees": [{"name": "Ivan Ogienko", "email": "io@ivanogienko.work"},
                 {"name": "", "email": "bot@ivanogienko.work"}],
    "organizer": {"email": "anisimov.n@ivanogienko.work", "name": "Nikolay Anisimov"},
    "url": "https://tldv.io/app/meetings/6b2a902af9c20b0013c40ac7",
    "extraProperties": {"conferenceId": "zwk-ubeo-whx"},
}
REAL_TRANSCRIPT = {"id": "t1", "meetingId": REAL_MEETING["id"], "data": [
    {"startTime": 0, "endTime": 1, "speaker": "Ivan Ogienko", "text": "Всем привет"},
    {"startTime": 2, "endTime": 64, "speaker": "Ivan Ogienko", "text": "Смотрим чертежи по проекту"},
    {"startTime": 1700, "endTime": 1757, "speaker": "Nikolay", "text": "Договорились"},
]}
REAL_NOTES = {"structuredNotes": [{"segmentId": "s", "timestamp": 242, "text": "x", "topicId": "t"}],
              "markdownContent": "## Итоги\n**Чертежи** согласованы", "topics": [{"id": "t", "order": 1, "title": "T"}]}


class RealFormat(unittest.TestCase):
    def test_js_date(self):
        utc = dt.timezone.utc
        self.assertEqual(parse_js_date(REAL_MEETING["happenedAt"]), dt.datetime(2026, 12, 22, 12, 0, 12, tzinfo=utc))
        self.assertEqual(parse_js_date("Tue Dec 22 2026 16:00:00 GMT+0400 (Gulf Standard Time)"),
                         dt.datetime(2026, 12, 22, 12, tzinfo=utc))
        self.assertIsNone(parse_js_date("что-то другое"))

    def test_meeting(self):
        m = parse_meeting(REAL_MEETING)
        self.assertEqual(m.started_at, dt.datetime(2026, 12, 22, 12, 0, 12, tzinfo=dt.timezone.utc))
        self.assertAlmostEqual(m.duration_min, 29.28, places=2)
        self.assertEqual(m.conference_id, "zwk-ubeo-whx")
        self.assertIn("io@ivanogienko.work", [e for e, _ in m.people])
        self.assertIn("anisimov.n@ivanogienko.work", [e for e, _ in m.people])

    def test_transcript_and_notes(self):
        t = parse_transcript(REAL_TRANSCRIPT)
        self.assertEqual(t.seconds, 1757)
        self.assertTrue(t.text.startswith("[00:00] Ivan Ogienko: Всем привет"))
        self.assertIn("[28:20] Nikolay: Договорились", t.text)
        self.assertEqual(parse_notes(REAL_NOTES), "Итоги\nЧертежи согласованы")

    def test_sanitizer_keeps_js_date(self):
        out = Sanitizer()(REAL_MEETING)
        self.assertEqual(out["happenedAt"], REAL_MEETING["happenedAt"])
        self.assertNotIn("Проверка", str(out))

    def test_backfill_started_at(self):
        db = Db(":memory:")
        db.add_meeting("a", title="X", started_at="", status="sent")
        self.assertTrue(db.fill_started_at("a", "2026-12-22T12:00:12+00:00"))
        self.assertFalse(db.fill_started_at("a", "2030-01-01T00:00:00+00:00"))
        self.assertEqual(db.meeting("a").started_at, "2026-12-22T12:00:12+00:00")


if __name__ == "__main__":
    unittest.main()
