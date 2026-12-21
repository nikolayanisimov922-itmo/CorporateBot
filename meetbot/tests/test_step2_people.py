"""Шаг 2: общий справочник app/people.py и команда /people (Asana подменена)."""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from aiogram.methods import SendMessage

from app import asana_assistant
from app.people import ALL_PEOPLE, corporate_people, match_people, match_person
from meetbot import people_check
from meetbot.__main__ import build_dispatcher
from meetbot.tests.helpers import make_svc
from meetbot.tests.test_step1_skeleton import IVAN, NIKOLAY, FakeBot, make_config, msg_update

CORPORATE_13 = ["ansiya", "alena", "alina", "ayana", "eva", "ilya", "may", "meerim", "mohammed",
                "omar", "polina", "tatiana", "vladimir"]


class CorporateBotUnchanged(unittest.TestCase):
    def test_same_13_people_in_same_order(self):
        self.assertEqual([p.key for p in asana_assistant.PEOPLE], CORPORATE_13)
        self.assertEqual([p.key for p in corporate_people()], CORPORATE_13)

    def test_managers_and_meetbot_only_people_not_in_corporate_lists(self):
        for tg in (388030123, 578077332, 1102883850, 14141002):
            self.assertNotIn(tg, asana_assistant.BY_TG)
        self.assertEqual(asana_assistant.MANAGERS, {388030123, 578077332})

    def test_labels_and_genitive_unchanged(self):
        by = asana_assistant.BY_KEY
        self.assertEqual(by["vladimir"].label, "Владимир / Vladimir")
        self.assertEqual(by["may"].label, "May")
        self.assertEqual(by["polina"].gen, "Полины")
        self.assertEqual(by["alena"].asana_gid, "1208244167441892")


class Matching(unittest.TestCase):
    CASES = {
        "Полина": "polina", "Полине": "polina", "Polina Zhikhareva": "polina", "Поля": "polina",
        "Аяну": "ayana", "Аяне": "ayana", "Саша": "alexander", "Александру": "alexander",
        "Андрею Круглову": "andrey", "Оля": "olga", "Ольге": "olga", "Ivan": "ivan", "Ивану": "ivan",
        "Мохаммед": "mohammed", "Алёна": "alena", "Татьяне": "tatiana", "May": "may",
        "Ilia Sveshnikov": "ilya", "Меерим": "meerim",
        "Ева Зеленко": "eva_z", "Eva Z.": "eva_z", "Ева З.": "eva_z", "Зеленко": "eva_z",
        "Ева Мухитдинова": "eva", "Eva M.": "eva", "Еве М.": "eva",
        "Настя": "anastasia", "Анастасии Тен": "anastasia", "Коля": "nikolay", "Николаю": "nikolay",
    }

    def test_known_names(self):
        for raw, key in self.CASES.items():
            p = match_person(raw)
            self.assertIsNotNone(p, raw)
            self.assertEqual(p.key, key, raw)

    def test_unknown_names(self):
        for raw in ("", "Сана", "подрядчик", "клиент", "все"):
            self.assertIsNone(match_person(raw), raw)

    def test_two_evas_are_ambiguous(self):
        for raw in ("Ева", "Eva", "Еве"):
            self.assertEqual(sorted(p.key for p in match_people(raw)), ["eva", "eva_z"], raw)
            self.assertIsNone(match_person(raw))

    def test_aliases_do_not_overlap(self):
        shared = {"Ева", "Eva"}  # имя двух сотрудниц — различаем по фамилии
        for p in ALL_PEOPLE:
            for a in p.aliases:
                hits = [x.key for x in match_people(a)]
                if a in shared:
                    self.assertIn(p.key, hits, a)
                else:
                    self.assertEqual(hits, [p.key], f"{a}: {hits}")


class FakeAsana:
    USERS = [
        {"gid": "u1", "name": "Polina Zhikhareva", "email": "zhikhareva.p@ivanogienko.work"},
        {"gid": "u2", "name": "Ivan Ogienko", "email": "io@ivanogienko.work"},
        {"gid": "u3", "name": "Aleksandr Studinikin", "email": "AS@ivanogienko.work"},
    ]
    PROJECTS = [
        {"gid": "p1", "name": "Polina Tasks", "resource_type": "project"},
        {"gid": "p2", "name": "Ayana Tasks", "resource_type": "project"},
        {"gid": "p3", "name": "Aleksandr CEO", "resource_type": "project"},
        {"gid": "p4", "name": "Маркетинг — общее", "resource_type": "project"},
    ]

    def __init__(self, token):
        self.token = token

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_all(self, path, params):
        if path == "/users":
            return self.USERS
        if path == "/portfolios/pf1/items":
            return self.PROJECTS
        raise AssertionError(path)

    async def get_one(self, path, params):
        if path == "/users/me":
            return {"gid": "u9", "name": "Ivan O.", "email": "ivan@other.example"}
        assert params["resource_type"] == "portfolio"
        return [{"gid": "pf0", "name": "Планерки старые"}, {"gid": "pf1", "name": "Планерки топ-менеджмента"}]


class PeopleCommand(unittest.TestCase):
    def setUp(self):
        asana_assistant.drop_cache()
        self.bot = FakeBot()
        self.dp = build_dispatcher(make_config(asana_token="t"), make_svc())

    def feed(self, uid, text):
        self.bot.sent.clear()
        with mock.patch.object(people_check, "AsanaClient", FakeAsana):
            asyncio.run(self.dp.feed_update(self.bot, msg_update(uid, text)))
        return "\n".join(m.text for m in self.bot.sent if isinstance(m, SendMessage))

    def test_pairs(self):
        pairs, orphans = people_check.pair_projects(FakeAsana.PROJECTS)
        self.assertEqual({k: [p["gid"] for p in v] for k, v in pairs.items()},
                         {"polina": ["p1"], "ayana": ["p2"], "alexander": ["p3"]})
        self.assertEqual([o["gid"] for o in orphans], ["p4"])

    def test_admin_report(self):
        out = self.feed(NIKOLAY, "/people")
        self.assertIn("✅ Полина → Polina Zhikhareva, gid u1", out)
        self.assertIn("✅ Александр → Aleksandr Studinikin", out)  # почта в другом регистре
        self.assertIn("❌ Ольга", out)
        self.assertIn("— Иван: в Asana не ищем", out)
        self.assertIn("❌ Анастасия: не найден в Asana (имя «Anastasia Ten»)", out)
        self.assertIn("Полина ← «Polina Tasks» · p1", out)
        self.assertIn("Александр ← «Aleksandr CEO» · p3", out)
        self.assertIn("«Маркетинг — общее» · p4", out)
        self.assertIn("Планерки топ-менеджмента", out)
        self.assertIn("🔑 Ключ ASANA_TOKEN принадлежит: Ivan O. (ivan@other.example), gid u9", out)
        self.assertIn("(в справочнике: 1216747195905674)", out)

    def test_manager_cannot_use_people(self):
        out = self.feed(IVAN, "/people")
        self.assertNotIn("Справочник", out)

    def test_split_message(self):
        parts = people_check.split_message("\n".join("x" * 100 for _ in range(100)))
        self.assertTrue(all(len(p) <= 4000 for p in parts))
        self.assertEqual(sum(p.count("x") for p in parts), 10000)


if __name__ == "__main__":
    unittest.main()


class SavedProjects(unittest.TestCase):
    def test_personal_projects_from_people_check(self):
        from app.people import ALL_BY_KEY
        want = {"ayana": "1216756685383983", "eva": "1217105774895961", "ilya": "1216446095759966",
                "polina": "1216747195905674", "tatiana": "1216705931008026",
                "alexander": "1217548210800947", "andrey": "1220566057398976",
                "eva_z": "1217115716120081", "anastasia": "1219501443559359",
                "nikolay": "1216412589682549"}
        got = {k: p.personal_project_gid for k, p in ALL_BY_KEY.items() if p.personal_project_gid}
        self.assertEqual(got, want)
