"""Шаг 1: каркас. Запуск из корня репозитория:  python -m unittest discover -s meetbot/tests -t .

Telegram подменён: FakeBot собирает всё, что бот «отправил», вместо сети.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiogram import Bot
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from meetbot.__main__ import build_dispatcher
from meetbot.config import MeetConfig, load_config

IVAN, ALEXANDER, NIKOLAY, STRANGER = 388030123, 578077332, 6661556626, 111222333


class FakeBot(Bot):
    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.sent: list = []

    async def __call__(self, method, request_timeout=None):  # noqa: D401
        self.sent.append(method)
        return True


def make_config(**kw) -> MeetConfig:
    base = dict(token="1:MEET", admin_id=NIKOLAY,
                google_token_file="/nonexistent/google_token.json",
                db_path="/tmp/x.db", log_path="/tmp/x.log")
    base.update(kw)
    return MeetConfig(**base)


_ids = iter(range(1, 10**6))


def msg_update(user_id: int, text: str) -> Update:
    user = User(id=user_id, is_bot=False, first_name="T")
    return Update(update_id=next(_ids), message=Message(
        message_id=next(_ids), date=dt.datetime.now(), text=text,
        chat=Chat(id=user_id, type="private"), from_user=user,
    ))


def cb_update(user_id: int, data: str) -> Update:
    user = User(id=user_id, is_bot=False, first_name="T")
    return Update(update_id=next(_ids), callback_query=CallbackQuery(
        id=str(next(_ids)), from_user=user, chat_instance="1", data=data,
    ))


class SkeletonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config()
        self.dp = build_dispatcher(self.config)
        self.bot = FakeBot()

    def feed(self, update: Update) -> list[str]:
        self.bot.sent.clear()
        asyncio.run(self.dp.feed_update(self.bot, update))
        return [m.text for m in self.bot.sent if isinstance(m, SendMessage)]

    def test_ivan_start_gets_menu(self):
        out = self.feed(msg_update(IVAN, "/start"))
        self.assertEqual(len(out), 1)
        self.assertIn("Здравствуйте, Иван", out[0])
        self.assertIsNotNone(self.bot.sent[0].reply_markup)

    def test_alexander_start_and_menu_button(self):
        self.assertIn("Александр", self.feed(msg_update(ALEXANDER, "/start"))[0])
        out = self.feed(msg_update(ALEXANDER, "📝 Поставить задачи"))
        self.assertIn("в разработке", out[0])

    def test_manager_free_text_ru_and_en(self):
        self.assertIn("Вопросы по встречам", self.feed(msg_update(IVAN, "что решили на планёрке?"))[0])
        self.assertIn("Questions", self.feed(msg_update(IVAN, "what did we decide?"))[0])

    def test_stranger_is_ignored_everywhere(self):
        for text in ("/start", "/status", "📝 Поставить задачи", "привет"):
            self.assertEqual(self.feed(msg_update(STRANGER, text)), [], text)
        self.feed(cb_update(STRANGER, "anything"))
        self.assertEqual(self.bot.sent, [])

    def test_admin_status_only(self):
        out = self.feed(msg_update(NIKOLAY, "/status"))
        self.assertEqual(len(out), 1)
        self.assertIn("статус", out[0])
        self.assertIn("⬜ TLDV_API_KEY", out[0])
        self.assertIn("✅ MEETBOT_TOKEN", out[0])
        self.assertNotIn("1:MEET", out[0])  # токены не показываем
        # /start — пояснение; меню и вопросы админу недоступны
        self.assertIn("только сообщения об ошибках", self.feed(msg_update(NIKOLAY, "/start"))[0])
        self.assertEqual(self.feed(msg_update(NIKOLAY, "📝 Поставить задачи")), [])
        self.assertEqual(self.feed(msg_update(NIKOLAY, "что решили?")), [])

    def test_manager_cannot_get_status(self):
        out = self.feed(msg_update(IVAN, "/status"))
        self.assertEqual(len(out), 1)
        self.assertNotIn("Настройки", out[0])

    def test_no_admin_configured(self):
        dp = build_dispatcher(make_config(admin_id=0))
        self.bot.sent.clear()
        asyncio.run(dp.feed_update(self.bot, msg_update(NIKOLAY, "/status")))
        self.assertEqual(self.bot.sent, [])


class ConfigTests(unittest.TestCase):
    def _load(self, meet_env: str, root_env: str = "") -> MeetConfig:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("meetbot.config.ROOT", Path(tmp)):
            (Path(tmp) / ".env").write_text(root_env)
            env = Path(tmp) / "meet.env"
            env.write_text(meet_env)
            return load_config(env)

    def test_requires_own_token(self):
        with self.assertRaises(RuntimeError):
            self._load("", "BOT_TOKEN=5:CORP\n")

    def test_token_must_differ_from_corporate(self):
        with self.assertRaises(RuntimeError):
            self._load("MEETBOT_TOKEN=5:CORP\n", "BOT_TOKEN=5:CORP\n")

    def test_shared_keys_from_root_env(self):
        c = self._load("MEETBOT_TOKEN=7:MEET\n",
                       "BOT_TOKEN=5:CORP\nADMIN_ID=6661556626\nASANA_TOKEN=a\nANTHROPIC_API_KEY=k\n")
        self.assertEqual(c.token, "7:MEET")
        self.assertEqual(c.admin_id, NIKOLAY)
        self.assertEqual(c.corporate_bot_token, "5:CORP")
        self.assertEqual(c.asana_token, "a")
        self.assertTrue(c.db_path.endswith("data/meetbot.db"))


if __name__ == "__main__":
    unittest.main()
