"""Этап 6: реестр пользователей бота.

Бот запоминает каждого, кто хоть раз им воспользовался (нажал /start или
написал сообщение). Список хранится в data/users.json и используется для рассылок.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

USERS_FILE = pathlib.Path("data") / "users.json"


class UserRegistry:
    def __init__(self) -> None:
        self._users: dict[str, dict] = {}
        self._blocked: set[int] = set()  # удалённые админом: бот их не запоминает и не отвечает им
        self._load()

    def _load(self) -> None:
        if USERS_FILE.exists():
            try:
                data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
                self._users = data.get("users", {})
                self._blocked = {int(x) for x in data.get("blocked", [])}
            except (json.JSONDecodeError, OSError):
                self._users = {}

    def _save(self) -> None:
        USERS_FILE.parent.mkdir(exist_ok=True)
        USERS_FILE.write_text(
            json.dumps({"users": self._users, "blocked": sorted(self._blocked)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def add(self, user_id: int, name: str = "", username: str = "") -> None:
        """Запоминает пользователя (или обновляет имя, если менялось)."""
        if user_id in self._blocked:
            return
        key = str(user_id)
        existing = self._users.get(key)
        if existing is None:
            self._users[key] = {
                "name": name,
                "username": username,
                "lang": "ru",
                "first_seen": dt.datetime.now().isoformat(timespec="seconds"),
            }
            self._save()
        elif existing.get("name") != name or existing.get("username") != username:
            existing["name"] = name
            existing["username"] = username
            self._save()

    def block(self, user_id: int) -> dict | None:
        """Удалить из бота: убрать из списка (рассылки, уведомления) и больше не отвечать."""
        entry = self._users.pop(str(user_id), None)
        self._blocked.add(int(user_id))
        self._save()
        return entry

    def unblock(self, user_id: int) -> bool:
        if int(user_id) not in self._blocked:
            return False
        self._blocked.discard(int(user_id))
        self._save()
        return True

    def is_blocked(self, user_id: int) -> bool:
        return user_id in self._blocked

    def blocked(self) -> list[int]:
        return sorted(self._blocked)

    def get_lang(self, user_id: int) -> str:
        return self._users.get(str(user_id), {}).get("lang", "ru")

    def set_lang(self, user_id: int, lang: str) -> None:
        entry = self._users.setdefault(str(user_id), {})
        entry["lang"] = lang
        self._save()

    def find_by_username(self, username: str) -> int | None:
        """ID пользователя по нику в Telegram (без учёта регистра и @)."""
        u = username.lstrip("@").lower()
        for key, entry in self._users.items():
            if (entry.get("username") or "").lower() == u:
                return int(key)
        return None

    def entries(self) -> list[tuple[int, str, str]]:
        """[(ID, имя, ник)] всех, кто писал боту."""
        return [(int(k), v.get("name", ""), v.get("username", "")) for k, v in self._users.items()]

    def all_ids(self) -> list[int]:
        return [int(k) for k in self._users]

    def count(self) -> int:
        return len(self._users)
