"""Настройки бота встреч.

Сначала читается meetbot/.env (свои ключи бота встреч), затем общий .env корпоративного
бота — оттуда берутся общие ключи (ANTHROPIC_API_KEY, ASANA_TOKEN, BOT_TOKEN, ADMIN_ID),
если в meetbot/.env их не задали. Значения из meetbot/.env важнее.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent  # ~/CorporateBot
MEETBOT_DIR = ROOT / "meetbot"

# Рабочий домен: почты сравниваются в нижнем регистре.
DOMAIN = "ivanogienko.work"


@dataclass(frozen=True)
class Manager:
    """Руководитель — единственные, кому бот отвечает (ТЗ, раздел 5)."""
    key: str
    name: str            # как называть в текстах («Поручил: Иван»)
    tg_id: int
    email: str           # как в Google Календаре; сравниваем в нижнем регистре
    extra_tz: str = ""   # доп. часовой пояс для времени встреч (Ивану — Нью-Йорк)
    sees: tuple[str, ...] = ()  # чужие почты, чьи встречи тоже видит (только дубль админа)
    test: bool = False          # дубль админа: задачи в Asana и напоминания не отправляются

    @property
    def access_emails(self) -> tuple[str, ...]:
        """Почты, по которым в SQL фильтруется доступ к встречам."""
        return tuple(dict.fromkeys(e.lower() for e in (self.email, *self.sees) if e))


MANAGERS: tuple[Manager, ...] = (
    Manager("ivan", "Иван", 388030123, "io@ivanogienko.work", "America/New_York"),
    Manager("alexander", "Александр", 578077332, "as@ivanogienko.work"),
)


@dataclass(frozen=True)
class Subscriber:
    """Сотрудник, которому приходит копия summary и транскрипта только по своим планёркам.
    Меню и функций бота у него нет. series — названия встреч (регистр, «ё» и даты не важны)."""
    key: str
    name: str
    tg_id: int
    email: str
    series: tuple[str, ...]


SUBSCRIBERS: tuple[Subscriber, ...] = (
    Subscriber("eva", "Ева", 237635470, "muhitdinova.e@" + DOMAIN,
               ("Планерка отдел разработки", "Планерка отдел дизайна")),
)


def subscriber_by_tg(tg_id: int) -> Subscriber | None:
    return next((s for s in SUBSCRIBERS if s.tg_id == tg_id), None)


def observer(admin_id: int) -> Manager:
    """Дубль для Николая (/copy_on): то же меню и кнопки, видит встречи Ивана и Александра.
    Тестовый режим: в Asana ничего не ставится, сотрудникам ничего не уходит."""
    return Manager("nikolay", "Николай", admin_id, "anisimov.n@" + DOMAIN,
                   sees=tuple(m.email for m in MANAGERS), test=True)


def manager_by_tg(tg_id: int) -> Manager | None:
    return next((m for m in MANAGERS if m.tg_id == tg_id), None)


def manager_by_email(email: str) -> Manager | None:
    email = (email or "").strip().lower()
    return next((m for m in MANAGERS if m.email.lower() == email), None)


def _get(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(value: str, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class MeetConfig:
    token: str                     # MEETBOT_TOKEN — токен бота встреч от BotFather
    admin_id: int                  # Николай: только ошибки и /status
    anthropic_api_key: str = ""
    asana_token: str = ""
    asana_workspace: str = "1208101192601755"
    corporate_bot_token: str = ""  # для напоминаний сотрудникам через @IODesignbot
    tldv_api_key: str = ""
    tldv_base_url: str = "https://pasta.tldv.io"
    drive_folder_id: str = ""      # папка Google Drive для транскриптов
    google_token_file: str = ""    # OAuth-токен служебной почты bot@ (Drive, Docs, Calendar)
    db_path: str = ""
    log_path: str = ""

    def is_admin(self, user_id: int) -> bool:
        return self.admin_id != 0 and user_id == self.admin_id

    def settings_report(self) -> list[tuple[str, bool]]:
        """Какие настройки заполнены (без значений — ключи не показываем)."""
        return [
            ("MEETBOT_TOKEN", bool(self.token)),
            ("ADMIN_ID", bool(self.admin_id)),
            ("ANTHROPIC_API_KEY", bool(self.anthropic_api_key)),
            ("ASANA_TOKEN", bool(self.asana_token)),
            ("CORPORATE_BOT_TOKEN / BOT_TOKEN", bool(self.corporate_bot_token)),
            ("TLDV_API_KEY", bool(self.tldv_api_key)),
            ("MEETBOT_DRIVE_FOLDER_ID", bool(self.drive_folder_id)),
            ("Google-токен (meetbot/google_token.json)", Path(self.google_token_file).is_file()),
        ]


def load_config(env_file: Path | None = None) -> MeetConfig:
    load_dotenv(env_file or MEETBOT_DIR / ".env")
    load_dotenv(ROOT / ".env")  # общие ключи; уже заданные выше не перезаписываются

    token = _get("MEETBOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Не задан MEETBOT_TOKEN. Впишите токен бота встреч от @BotFather "
            "в файл meetbot/.env (пример — meetbot/.env.example)."
        )
    if token == _get("BOT_TOKEN"):
        raise RuntimeError(
            "MEETBOT_TOKEN совпадает с BOT_TOKEN корпоративного бота. "
            "Для бота встреч нужен отдельный бот в @BotFather."
        )
    return MeetConfig(
        token=token,
        admin_id=_int(_get("MEETBOT_ADMIN_ID") or _get("ADMIN_ID")),
        anthropic_api_key=_get("ANTHROPIC_API_KEY"),
        asana_token=_get("ASANA_TOKEN"),
        asana_workspace=_get("ASANA_WORKSPACE") or "1208101192601755",
        corporate_bot_token=_get("CORPORATE_BOT_TOKEN") or _get("BOT_TOKEN"),
        tldv_api_key=_get("TLDV_API_KEY"),
        tldv_base_url=_get("TLDV_BASE_URL") or "https://pasta.tldv.io",
        drive_folder_id=_get("MEETBOT_DRIVE_FOLDER_ID"),
        google_token_file=str(ROOT / (_get("MEETBOT_GOOGLE_TOKEN") or "meetbot/google_token.json")),
        db_path=str(ROOT / (_get("MEETBOT_DB") or "data/meetbot.db")),
        log_path=str(ROOT / (_get("MEETBOT_LOG") or "logs/meetbot.log")),
    )
