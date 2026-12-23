"""Общие заготовки тестов: подменённые Telegram, Claude, tl;dv, Google, Asana."""
from __future__ import annotations

import datetime as dt
import itertools

from aiogram import Bot
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from meetbot.config import MeetConfig
from meetbot.db import Db
from meetbot.services import Services

IVAN, ALEXANDER, NIKOLAY, STRANGER = 388030123, 578077332, 6661556626, 111222333
_ids = itertools.count(1)


class FakeBot(Bot):
    """Вместо сети — список всего, что бот отправил."""

    def __init__(self) -> None:
        super().__init__(token="42:TEST")
        self.sent: list = []
        self.forbidden: set[int] = set()
        self.not_found: set[int] = set()   # ни разу не открывали бота — «chat not found»

    async def __call__(self, method, request_timeout=None):  # noqa: D401
        chat = getattr(method, "chat_id", None)
        if chat in self.forbidden and isinstance(method, (SendMessage, SendDocument)):
            from aiogram.exceptions import TelegramForbiddenError

            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        if chat in self.not_found and isinstance(method, (SendMessage, SendDocument)):
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        self.sent.append(method)
        if isinstance(method, (SendMessage, SendDocument)):
            return Message(message_id=next(_ids), date=dt.datetime.now(),
                           chat=Chat(id=chat or 1, type="private"), text=getattr(method, "text", None))
        return True

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [m.text for m in self.sent if isinstance(m, (SendMessage, EditMessageText))
                and (chat_id is None or getattr(m, "chat_id", None) == chat_id)]

    def buttons(self) -> list[str]:
        out = []
        for m in self.sent:
            markup = getattr(m, "reply_markup", None)
            for row in getattr(markup, "inline_keyboard", None) or []:
                out += [b.text for b in row]
        return out

    def all_text(self) -> str:
        return "\n".join(t or "" for t in self.texts())


def make_config(**kw) -> MeetConfig:
    base = dict(token="1:MEET", admin_id=NIKOLAY, google_token_file="/nonexistent/google_token.json",
                db_path=":memory:", log_path="/tmp/x.log", asana_token="asana")
    base.update(kw)
    return MeetConfig(**base)


class RecordingHealth:
    def __init__(self):
        self.alerts, self.fails, self.oks = [], [], []

    async def ok(self, source):
        self.oks.append(source)

    async def fail(self, source, err):
        self.fails.append((source, str(err)))

    async def alert(self, text):
        self.alerts.append(text)

    def summary(self):
        return []


def make_svc(config: MeetConfig | None = None, ai=None, google=None, corporate_bot=None) -> Services:
    config = config or make_config()
    return Services(config=config, db=Db(":memory:"), ai=ai, google=google, health=RecordingHealth(),
                    corporate_bot=corporate_bot)


def msg_update(user_id: int, text: str) -> Update:
    user = User(id=user_id, is_bot=False, first_name="T")
    return Update(update_id=next(_ids), message=Message(
        message_id=next(_ids), date=dt.datetime.now(), text=text,
        chat=Chat(id=user_id, type="private"), from_user=user,
    ))


def cb_update(user_id: int, data: str) -> Update:
    user = User(id=user_id, is_bot=False, first_name="T")
    msg = Message(message_id=next(_ids), date=dt.datetime.now(), text="x",
                  chat=Chat(id=user_id, type="private"), from_user=user)
    return Update(update_id=next(_ids), callback_query=CallbackQuery(
        id=str(next(_ids)), from_user=user, chat_instance="1", data=data, message=msg,
    ))
