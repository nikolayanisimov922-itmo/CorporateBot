"""Настройки бота.

Все ключи читаются из файла .env (см. .env.example).
Один файл настроек на весь проект — как в плане.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default: str = "") -> str:
    """Читает переменную окружения и убирает случайные пробелы по краям."""
    return os.getenv(name, default).strip()


def _int(value: str, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: str, default: float) -> float:
    try:
        return float(value.replace(",", "."))
    except (AttributeError, ValueError):
        return default


def _ids(value: str) -> list[int]:
    """Разбирает список Telegram ID из строки «123, 456 789»."""
    out: list[int] = []
    for part in value.replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if part:
            try:
                out.append(int(part))
            except ValueError:
                pass
    return out


@dataclass
class Config:
    # --- Этап 1: нужно уже сейчас ---
    bot_token: str
    admin_id: int
    # Ник администратора в Telegram (без @) — для контакта в разделе «Помощь».
    support_username: str = ""

    # --- Этап 4: Claude (понадобится позже) ---
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5"

    # --- Этап 2: Notion (понадобится позже) ---
    notion_token: str = ""
    notion_root_page: str = ""
    # Домен опубликованного сайта Notion (напр. mirror-psychology-ae8.notion.site).
    # Если задан — бот даёт публичные ссылки, которые открываются у всех.
    notion_public_domain: str = ""

    # --- Этап 6: получатели адресных рассылок {имя переменной .env -> [ID]} ---
    broadcast_ids: dict = field(default_factory=dict)

    # --- Этап 5: автообновление базы (минуты; 0 — выключено) ---
    refresh_interval_min: int = 60

    # --- Этап 7: Google Sheets ---
    # sheet_ids: {имя переменной из .env -> ID таблицы}. Своя таблица на каждую форму.
    sheet_ids: dict = field(default_factory=dict)
    google_credentials_file: str = "google_credentials.json"

    # Таблица «План/факт расходов» (комплектаторы и ПМ).
    expenses_sheet_id: str = ""

    # --- Раздел «📈 Управление» (только руководители + админ) ---
    mgmt_ids: list = field(default_factory=list)
    mgmt_projects_sheet_id: str = ""
    mgmt_plan_sheet_id: str = ""
    mgmt_hiring_sheet_id: str = ""
    # Зеркало финансовой таблицы «ДДС ОАЭ 2026» (Apps Script deploy/sync_finance.gs).
    mgmt_finance_sheet_id: str = ""
    # «Транскрибация встреч» (tl;dv → Apps Script). Боту — «Редактор» (ставит отметку в H).
    meetings_sheet_id: str = ""
    # «📊 Анализ чатов WhatsApp»: адрес сервиса wa-collector и кому доступно (+ админ).
    wa_monitor_url: str = "http://127.0.0.1:8001"
    wa_monitor_ids: list = field(default_factory=list)
    # Утренний дайджест руководителей (app/digest.py).
    asana_token: str = ""  # личный токен Asana (только чтение) — ASANA_TOKEN в .env
    asana_workspace: str = "1208101192601755"
    digest_model: str = "claude-sonnet-5-5"
    digest_start: object = None  # дата первой рассылки (раньше — только /digest_test)
    amocrm_domain: str = "ivanogienko.amocrm.ru"
    amocrm_token: str = ""  # долгосрочный токен внешней интеграции amoCRM (только чтение в коде)
    sales_sheet_id: str = ""  # «IO Design Master Dashboard» — блок «💼 Продажи» в дайджесте
    digest_sales_for: tuple = ()  # кому блок продаж: nikolay / alexander / ivan
    mgmt_projects_usa_sheet_id: str = ""  # «USA_Мастер-таблица_2026»
    # «🎬 Сценарий ролика» (app/scenario_*.py, база знаний content_kb/).
    scenario_ids: list = field(default_factory=list)
    scenario_model: str = "claude-opus-5-5"
    scenario_web_search_tool: str = "web_search_20250305"
    scenario_google_token: str = "content_kb/tools/token.json"  # ключ Google Диска bot@ (не в git)
    # Таблица отпусков (HR) — для «🌴 Мой отпуск». Боту — доступ «Читатель».
    vacation_sheet_id: str = ""
    # Модель для «💬 Спросить»; пусто — та же, что у всего бота.
    mgmt_model: str = ""

    # --- Контроль денег: Claude и хостинг ---
    # Предупредить, когда на Claude останется меньше этой суммы ($).
    claude_low_balance_usd: float = 2.0
    # День месяца для напоминания об оплате Hetzner (0 — выключено).
    hosting_reminder_day: int = 1
    # Необязательная подпись к напоминанию, напр. «≈ 5 €».
    hosting_monthly_cost: str = ""

    def is_admin(self, user_id: int) -> bool:
        """True только для владельца бота (по числовому Telegram ID)."""
        return self.admin_id != 0 and user_id == self.admin_id

    def is_wa_monitor(self, user_id: int) -> bool:
        """Доступ к «📊 Анализ чатов WhatsApp»: WA_MONITOR_ALLOWED_IDS и админ."""
        return user_id in self.wa_monitor_ids or self.is_admin(user_id)

    def is_mgmt(self, user_id: int) -> bool:
        """Доступ к «📈 Управление»: руководители из MGMT_IDS и админ."""
        return user_id in self.mgmt_ids or self.is_admin(user_id)

    @property
    def mgmt_sheet_ids(self) -> dict:
        return {
            "projects": self.mgmt_projects_sheet_id,
            "plan": self.mgmt_plan_sheet_id,
            "hiring": self.mgmt_hiring_sheet_id,
            "finance": self.mgmt_finance_sheet_id,
        }


# «Финансы - для бота» (Мой диск Николая) — зеркало «ДДС ОАЭ 2026».
FINANCE_DEFAULT_SHEET = "1DZgGpfD2fBMyS1xDvPv5pfkx4Wa6Fj1oYeK6iEj4djY"
# «Транскрибация встреч» (tl;dv → Apps Script). Боту выдан «Редактор».
# «📊 Анализ чатов WhatsApp» — если WA_MONITOR_ALLOWED_IDS не задан: Александр, Иван,
# Татьяна, Илья, Полина, Ева (админ Николай видит раздел всегда).
WA_MONITOR_DEFAULT_IDS = "578077332,388030123,678564142,1407517553,9215182426,237635470"
# Утренний дайджест: первая настоящая рассылка (до неё — только /digest_test).
DIGEST_DEFAULT_START = "2026-12-11"
# «USA_Мастер-таблица_2026» — бот добавлен читателем.
SALES_DEFAULT_SHEET = "1NBh2mmWo_-TsbanWPMenmQ5wedD2YM1cS19dCx23amo"
USA_MASTER_DEFAULT_SHEET = "1egVWy5gZWYDDd6JpJY0NYMNkxcuBOuTMPESrvwS5N_E"


def _date(value: str):
    import datetime as _dt

    try:
        return _dt.date.fromisoformat(value.strip())
    except ValueError:
        return _dt.date(2026, 12, 11)


MEETINGS_DEFAULT_SHEET = "1CauJd55i_JvINzQayn2GicrSdASpZ9C6db8_0eYTEI0"


def load_config() -> Config:
    from app.expenses import DEFAULT_SHEET_ID as EXPENSES_DEFAULT_SHEET

    token = _get("BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "BOT_TOKEN не задан.\n"
            "Скопируйте .env.example в .env (команда: cp .env.example .env) "
            "и впишите токен бота из @BotFather."
        )

    admin_raw = _get("ADMIN_ID", "0") or "0"
    try:
        admin_id = int(admin_raw)
    except ValueError:
        raise RuntimeError(
            "ADMIN_ID должен быть числом (узнать свой ID: напишите @userinfobot)."
        )

    sheet_ids: dict[str, str] = {}

    # Отдельные таблицы для «Договорённости с клиентом» и «Черный ящик».
    for env_name in ("GOOGLE_SHEET_AGREEMENTS", "GOOGLE_SHEET_BLACKBOX"):
        value = _get(env_name)
        if value:
            sheet_ids[env_name] = value

    # Списки получателей адресных рассылок по пресетам.
    from app.broadcasts import PRESETS

    broadcast_ids: dict[str, list] = {}
    for preset in PRESETS.values():
        env_name = preset.get("ids_env")
        if env_name:
            ids = _ids(_get(env_name))
            if ids:
                broadcast_ids[env_name] = ids

    return Config(
        bot_token=token,
        admin_id=admin_id,
        support_username=_get("SUPPORT_USERNAME").lstrip("@"),
        anthropic_api_key=_get("ANTHROPIC_API_KEY"),
        anthropic_model=_get("ANTHROPIC_MODEL", "claude-haiku-4-5"),
        notion_token=_get("NOTION_TOKEN"),
        notion_root_page=_get("NOTION_ROOT_PAGE"),
        notion_public_domain=_get("NOTION_PUBLIC_DOMAIN"),
        broadcast_ids=broadcast_ids,
        refresh_interval_min=_int(_get("REFRESH_INTERVAL_MIN", "60"), 60),
        sheet_ids=sheet_ids,
        google_credentials_file=_get(
            "GOOGLE_CREDENTIALS_FILE", "google_credentials.json"
        ),
        expenses_sheet_id=_get("GOOGLE_SHEET_EXPENSES") or EXPENSES_DEFAULT_SHEET,
        mgmt_ids=_ids(_get("MGMT_IDS")),
        mgmt_projects_sheet_id=_get("MGMT_PROJECTS_SHEET_ID"),
        mgmt_plan_sheet_id=_get("MGMT_PLAN_SHEET_ID"),
        mgmt_hiring_sheet_id=_get("MGMT_HIRING_SHEET_ID"),
        mgmt_finance_sheet_id=_get("MGMT_FINANCE_SHEET_ID") or FINANCE_DEFAULT_SHEET,
        meetings_sheet_id=_get("MEETINGS_SHEET_ID") or MEETINGS_DEFAULT_SHEET,
        wa_monitor_url=_get("WA_MONITOR_URL") or "http://127.0.0.1:8001",
        asana_token=_get("ASANA_TOKEN"),
        asana_workspace=_get("ASANA_WORKSPACE") or "1208101192601755",
        digest_model=_get("DIGEST_MODEL") or "claude-sonnet-5-5",
        digest_start=_date(_get("DIGEST_START_DATE") or DIGEST_DEFAULT_START),
        mgmt_projects_usa_sheet_id=_get("MGMT_PROJECTS_USA_SHEET_ID") or USA_MASTER_DEFAULT_SHEET,
        amocrm_domain=_get("AMOCRM_DOMAIN") or "ivanogienko.amocrm.ru",
        amocrm_token=_get("AMOCRM_TOKEN"),
        sales_sheet_id=_get("SALES_SHEET_ID") or SALES_DEFAULT_SHEET,
        digest_sales_for=tuple(x.strip() for x in (_get("DIGEST_SALES_FOR") or "nikolay,alexander").split(",") if x.strip()),
        # Андрей Круглов, Иван, Ольга (@omozhett) (+ админ всегда). Натали — добавить, когда будет ID.
        scenario_ids=_ids(_get("SCENARIO_ALLOWED_IDS") or "14141002,388030123,1102883850,459216536"),
        scenario_model=_get("SCENARIO_MODEL") or "claude-opus-5-5",
        scenario_web_search_tool=_get("SCENARIO_WEB_SEARCH_TOOL") or "web_search_20250305",
        scenario_google_token=_get("SCENARIO_GOOGLE_TOKEN") or "content_kb/tools/token.json",
        wa_monitor_ids=_ids(_get("WA_MONITOR_ALLOWED_IDS") or WA_MONITOR_DEFAULT_IDS),
        mgmt_model=_get("MGMT_MODEL"),
        vacation_sheet_id=_get("VACATION_SHEET_ID"),
        claude_low_balance_usd=_float(_get("CLAUDE_LOW_BALANCE_USD", "2"), 2.0),
        # 1–28, чтобы день существовал в любом месяце; 0 — выключено.
        hosting_reminder_day=max(0, min(28, _int(_get("HOSTING_REMINDER_DAY", "1"), 1))),
        hosting_monthly_cost=_get("HOSTING_MONTHLY_COST"),
    )
