"""Утренний дайджест руководителей: получатели, расписание, сборка, отправка.

Порядок блоков: 💼 Продажи (DIGEST_SALES_FOR) → 💬 WhatsApp → 🗂 Asana → 💰 Мастер-таблица → 💡 Наблюдения.
Ошибка одного блока не мешает остальным (вместо него — строка «недоступен»).

Получатели (пн–сб, в воскресенье не шлём):
  Александр, Николай — 08:30 по Дубаю (сбор в 08:20, один на двоих);
  Иван — 11:00 по Нью-Йорку (зимой 20:00, летом 19:00 по Дубаю; переход сам).
Окно каждого — с его прошлого дайджеста (впервые — сутки, в понедельник — с субботы).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import math
import pathlib
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from app import digest_amo, digest_asana, digest_master, digest_sales, digest_whatsapp
from app.digest_common import MONTHS_GEN
from app.management_data import read_tables
from app.wa_monitor import WaMonitorError, analyze, split_lines

UTC = dt.timezone.utc
BUILD_BEFORE = dt.timedelta(minutes=10)
LATE_LIMIT = dt.timedelta(hours=3)  # бот был выключен дольше — дайджест за этот день не шлём


@dataclass(frozen=True)
class Recipient:
    key: str
    name: str
    user_id: int
    tz: str
    hour: int
    minute: int
    us_first: bool = False
    nikolay: bool = False


RECIPIENTS = [
    Recipient("alexander", "Александр", 578077332, "Asia/Dubai", 8, 30),
    Recipient("nikolay", "Николай", 6661556626, "Asia/Dubai", 8, 30, nikolay=True),
    Recipient("ivan", "Иван", 388030123, "America/New_York", 11, 0, us_first=True),
]
BY_KEY = {r.key: r for r in RECIPIENTS}
BY_ID = {r.user_id: r for r in RECIPIENTS}
NAMES_DAT = {"alexander": "Александра", "nikolay": "Николая", "ivan": "Ивана"}


def slots() -> dict[str, list[Recipient]]:
    """Получатели с одинаковым временем отправки собираются один раз."""
    out: dict[str, list[Recipient]] = {}
    for r in RECIPIENTS:
        out.setdefault(f"{r.tz}|{r.hour:02d}:{r.minute:02d}", []).append(r)
    return out


def send_time(r: Recipient, local_day: dt.date) -> dt.datetime:
    return dt.datetime(local_day.year, local_day.month, local_day.day, r.hour, r.minute, tzinfo=ZoneInfo(r.tz))


# --- хранилище ---------------------------------------------------------------------------

STORE_FILE = pathlib.Path("data") / "digest.json"


class DigestStore:
    def __init__(self, path: pathlib.Path = STORE_FILE) -> None:
        self.path = path
        self.data: dict = {"asana_state": {}, "summaries": {}, "recipients": {}, "slots": {}}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                logging.warning("Не удалось прочитать %s — начинаю заново.", path)

    def save(self) -> None:
        if len(self.data["summaries"]) > 500:
            for k in list(self.data["summaries"])[:-500]:
                del self.data["summaries"][k]
        try:
            self.path.parent.mkdir(exist_ok=True)
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            logging.exception("Не удалось сохранить %s", self.path)

    def rec(self, key: str) -> dict:
        return self.data["recipients"].setdefault(key, {})


# --- сборка ----------------------------------------------------------------------------------

@dataclass
class Built:
    recipient: Recipient
    messages: list[str]
    asana_snap: dict | None
    master_snap: dict | None
    context: str = ""
    sales_snap: dict | None = None
    amo_snap: dict | None = None  # полные данные для чата «💬 Задать вопрос по дайджесту»
    built_at: dt.datetime | None = None  # момент сбора данных — с него начнётся следующее окно


# --- контекст для вопросов руководителя ---------------------------------------------------

CTX_DIR = pathlib.Path("data") / "digest_ctx"


def save_context(chat_id: int, key: str, text: str) -> None:
    """Контекст — отдельно для каждого чата и получателя (у админа бывают тесты за троих)."""
    try:
        CTX_DIR.mkdir(parents=True, exist_ok=True)
        (CTX_DIR / f"{chat_id}_{key}.txt").write_text(text, encoding="utf-8")
    except OSError:
        logging.exception("Дайджест: не удалось сохранить контекст")


def load_context(chat_id: int, key: str) -> str | None:
    f = CTX_DIR / f"{chat_id}_{key}.txt"
    try:
        return f.read_text(encoding="utf-8") if f.exists() else None
    except OSError:
        return None


def _asana_context(asana, today: dt.date) -> str:
    from app.digest_asana import STATUS_RU, WILL_RE
    from app.digest_common import first_name, project_type

    lines = []
    for p in sorted(asana.projects, key=lambda p: p.number):
        last = asana.last_action.get(p.gid, "")[:10] or "больше 3 недель назад"
        blocks = [f"{b}: {'завершён' if ts and all(x.completed for x in ts) else 'в работе'}" for b, ts in p.blocks()]
        open_tasks = [t for t in p.tasks if not t.completed]
        overdue = [t for t in open_tasks if t.due_on and t.due_on < today.isoformat()]
        soon = sorted((t for t in open_tasks if t.due_on), key=lambda t: t.due_on)[:5]
        will = [t.name for t in p.tasks if WILL_RE.search(t.name)]
        lines.append(
            f"### {p.name}\n"
            f"стадия: {p.stage}; тип: {project_type(p.number)}; статус: {STATUS_RU.get(p.status, 'нет отчёта')}; "
            f"ответственный: {p.owner or 'нет'}; команда: {', '.join(first_name(m) for m in p.members) or '—'}; "
            f"плановая дата: {p.plan_date or 'нет'}; создан: {p.created_at.date() if p.created_at else '—'}; "
            f"последнее действие людей: {last}\n"
            + (f"блоки: {'; '.join(blocks)}\n" if blocks else "")
            + (f"отметки: {'; '.join(t + (' (закрыта)' if any(x.completed for x in p.tasks if x.name == t) else '') for t in will)}\n" if will else "")
            + f"задач: всего {len(p.tasks)}, открыто {len(open_tasks)}, просрочено {len(overdue)}"
            + (f"; ближайшие: {'; '.join(f'{t.name} ({t.due_on})' for t in soon)}" if soon else "")
            + (f"\nпоследний отчёт ({p.status_at.date() if p.status_at else '—'}): {p.status_text.strip()[:800]}" if p.status_text.strip() else "")
            + "".join(f"\nотчёт {u.created_at.date()} ({u.author}): {u.text.strip()[:500]}" for u in p.updates[-3:]
                      if u.gid != p.status_gid)
        )
    if asana.archived:
        lines.append("### Архивные клиентские проекты\n" + ", ".join(sorted(asana.archived.values())))
    return "\n\n".join(lines)


def _master_context(markets: dict) -> str:
    from app.digest_master import MARKETS, _money

    out = []
    for key, m in markets.items():
        flag, label, cur = MARKETS[key]
        if m is None:
            out.append(f"{label}: таблица недоступна")
            continue
        rows = [f"{label} ({'UAE' if key == 'uae' else 'USA'}): дизайн — получено {_money(m.received, cur)}, "
                f"осталось получить {_money(m.remaining, cur)}"]
        nums = sorted(set(m.names) | set(m.sat))
        for n in nums:
            st = "; ".join(f"{d}: {v[n]}" for d, v in m.statuses.items() if v.get(n))
            rows.append(f"- {m.names.get(n) or n} | тип: {m.types.get(n) or '—'} | {st or 'статусов нет'} | "
                        f"оценка клиента: {m.sat.get(n) or '—'}")
        out.append("\n".join(rows))
    return "\n\n".join(out)


def window_start(r: Recipient, rec: dict, now: dt.datetime) -> dt.datetime:
    last = rec.get("last_sent")
    if last:
        return dt.datetime.fromisoformat(last)
    local = now.astimezone(ZoneInfo(r.tz))
    return now - dt.timedelta(hours=48 if local.weekday() == 0 else 24)


def wa_hours(start: dt.datetime, now: dt.datetime) -> int:
    return max(1, min(336, math.ceil((now - start).total_seconds() / 3600)))


def _read_market(sheets, sheet_id: str):
    return read_tables(sheets.spreadsheet(sheet_id))


async def build(
    recipients: list[Recipient],
    config,
    sheets,
    answerer,
    store: DigestStore,
    now: dt.datetime | None = None,
) -> list[Built]:
    now = now or dt.datetime.now(UTC)
    starts = {r.key: window_start(r, store.rec(r.key), now) for r in recipients}

    # 💬 WhatsApp: один вызов на каждое окно (у Александра и Николая обычно одно).
    wa: dict[int, list | None] = {}
    wa_raw: dict[int, str] = {}
    for h in sorted({wa_hours(s, now) for s in starts.values()}):
        try:
            data = await analyze(config.wa_monitor_url, h)
            wa_raw[h] = data.get("report") or ""
            wa[h] = await digest_whatsapp.review(digest_whatsapp.parse(wa_raw[h]), answerer, config.digest_model)
        except WaMonitorError as err:
            logging.error("Дайджест: WhatsApp недоступен: %s", err)
            wa[h] = None

    # 🗂 Asana: один сбор на всех получателей этого времени.
    asana = None
    if config.asana_token:
        try:
            asana = await digest_asana.collect(
                config.asana_token, config.asana_workspace, min(starts.values()), store.data["asana_state"]
            )
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: Asana недоступна")
    else:
        logging.warning("Дайджест: нет ASANA_TOKEN — блок Asana пропущен")

    # 💰 Мастер-таблицы UAE и USA.
    markets: dict[str, digest_master.Market | None] = {}
    for key, sid in (("uae", config.mgmt_projects_sheet_id), ("usa", config.mgmt_projects_usa_sheet_id)):
        try:
            if not sid or sheets is None:
                raise RuntimeError("нет ID таблицы или Google Sheets не подключены")
            markets[key] = digest_master.parse_market(key, await asyncio.to_thread(_read_market, sheets, sid))
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: мастер-таблица %s недоступна", key)
            markets[key] = None

    # 💼 Продажи: таблица «Master Dashboard» — только для получателей из DIGEST_SALES_FOR.
    sales_data = None
    sales_for = set(getattr(config, "digest_sales_for", ()) or ())
    if sales_for & {r.key for r in recipients} and getattr(config, "sales_sheet_id", ""):
        try:
            sales_data = await asyncio.to_thread(
                digest_sales.read_sheet, config.sales_sheet_id, config.scenario_google_token, sheets)
        except Exception:  # noqa: BLE001
            logging.exception("Дайджест: таблица продаж недоступна")

    # 📊 amoCRM (только чтение): один сбор на каждое окно получателей блока продаж.
    amo_days: dict[int, object] = {}
    if getattr(config, "amocrm_token", ""):
        from app.amocrm import AmoClient

        for since in sorted({int(starts[r.key].timestamp()) for r in recipients if r.key in sales_for}):
            try:
                async with AmoClient(config.amocrm_domain, config.amocrm_token) as api:
                    amo_days[since] = await digest_amo.collect(api, since)
            except Exception:  # noqa: BLE001
                logging.exception("Дайджест: amoCRM недоступен")
                amo_days[since] = None

    async def summarize(gid: str, text: str) -> str:
        cache = store.data["summaries"]
        if gid in cache:
            return cache[gid]
        short = " ".join(text.split())[:220]
        if answerer is not None:
            try:
                short = await answerer.summarize_status_update(text, model=config.digest_model) or short
            except Exception:  # noqa: BLE001
                logging.exception("Дайджест: Claude не сократил отчёт")
                return short
        cache[gid] = short
        return short

    asana_numbers = {p.number.upper() for p in asana.projects} if asana else None
    stages = digest_asana.stage_map(asana)
    out = []
    for r in recipients:
        rec = store.rec(r.key)
        local = now.astimezone(ZoneInfo(r.tz))
        date_ru = f"{local.day} {MONTHS_GEN[local.month - 1]}"
        blocks: list[str] = [f"☀️ <b>Дайджест руководителя</b> · {date_ru}"]

        blocks.append("\n".join(digest_whatsapp.render(wa.get(wa_hours(starts[r.key], now)), r.key, stages)))

        asana_snap = None
        if asana is not None:
            try:
                view = await digest_asana.render(
                    asana, rec.get("asana"), starts[r.key], local.date(), summarize, r.us_first, r.nikolay
                )
                asana_snap = view.snapshot
                lines = [f"🗂 <b>ASANA — {date_ru}</b>"]
                for head, items in view.sections:
                    lines += ["", head] + items
                blocks.append("\n".join(lines))
            except Exception:  # noqa: BLE001
                logging.exception("Дайджест: не удалось собрать блок Asana для %s", r.key)
                blocks.append("🗂 <b>ASANA</b>\nБлок Asana недоступен")
        else:
            blocks.append("🗂 <b>ASANA</b>\nБлок Asana недоступен")

        money, changes, master_snap = digest_master.render(markets, rec.get("master"), r.us_first, asana_numbers)
        mlines = ["💰 <b>МАСТЕР-ТАБЛИЦА</b>"] + money
        if changes:
            mlines += ["", "<b>Изменения в таблицах</b>"] + changes
        blocks.append("\n".join(mlines))

        sales_snap, sales_ctx, amo_snap = None, "", None
        if r.key in sales_for:
            parts: list[str] = []
            if sales_data is None:
                parts = ["📋 Таблица продаж недоступна"]
            else:
                try:
                    parts, sales_snap = digest_sales.render(sales_data, rec.get("sales"), local.date())
                    sales_ctx = digest_sales.context(sales_data, local.date())
                except Exception:  # noqa: BLE001
                    logging.exception("Дайджест: не удалось разобрать таблицу продаж")
                    parts = ["📋 Таблица продаж: не удалось разобрать, проверьте листы «Сделки» и «Продажи»"]
            if getattr(config, "amocrm_token", ""):
                day = amo_days.get(int(starts[r.key].timestamp()))
                amo_lines = ["📊 amoCRM недоступен"]
                if day is not None:
                    try:
                        amo_lines, amo_snap = digest_amo.render(day, rec.get("amo"), config.amocrm_domain)
                    except Exception:  # noqa: BLE001
                        logging.exception("Дайджест: не удалось собрать часть amoCRM")
                        amo_lines = ["📊 amoCRM: не удалось собрать сводку"]
                parts += ([""] if parts else []) + amo_lines
                sales_ctx += "\n\namoCRM (Lead funnel):\n" + html.unescape(re.sub(r"<[^>]+>", "", "\n".join(amo_lines)))
            # нет ни одной части — блока нет
            if parts:
                blocks.insert(1, "\n".join(["💼 <b>ПРОДАЖИ</b>", ""] + parts))  # продажи — первыми

        if answerer is not None:
            plain = html.unescape(re.sub(r"<[^>]+>", "", "\n\n".join(blocks[1:])))
            try:
                obs = await answerer.digest_observations(plain, model=config.digest_model)
                if obs:
                    blocks.append("💡 <b>НАБЛЮДЕНИЯ</b>\n" + html.escape(obs))
            except Exception:  # noqa: BLE001
                logging.exception("Дайджест: Claude не написал наблюдения")

        h = wa_hours(starts[r.key], now)
        context = "\n\n".join([
            f"Сегодня {local:%d.%m.%Y %H:%M} ({r.tz}). Получатель: {r.name}. Все суммы ОАЭ — AED, США — USD.",
            "== ДАЙДЖЕСТ, КОТОРЫЙ ПОЛУЧИЛ РУКОВОДИТЕЛЬ ==\n" + html.unescape(re.sub(r"<[^>]+>", "", "\n\n".join(blocks))),
            f"== WHATSAPP: ПОЛНЫЙ ОТЧЁТ СЕРВИСА ЗА {h} Ч (все рынки, только проблемные чаты) ==\n"
            + (wa_raw.get(h) or "недоступен"),
            "== ASANA: ВСЕ КЛИЕНТСКИЕ ПРОЕКТЫ ==\n" + (_asana_context(asana, local.date()) if asana else "недоступна"),
            "== МАСТЕР-ТАБЛИЦЫ ==\n" + _master_context(markets),
        ] + (["== ПРОДАЖИ (таблица Master Dashboard) ==\n" + sales_ctx] if sales_ctx else []))
        out.append(Built(r, pack(blocks), asana_snap, master_snap, context, built_at=now, sales_snap=sales_snap,
                         amo_snap=amo_snap))
    store.save()  # кэш сокращённых отчётов и состояние Asana
    return out


def pack(blocks: list[str], limit: int = 4000) -> list[str]:
    """Блоки → сообщения ≤4000 символов; длинный блок режется по строкам."""
    msgs, cur = [], ""
    for b in blocks:
        parts = split_lines(b, limit) if len(b) > limit else [b]
        for part in parts:
            if cur and len(cur) + len(part) + 2 > limit:
                msgs.append(cur)
                cur = ""
            cur = f"{cur}\n\n{part}" if cur else part
    if cur:
        msgs.append(cur)
    return msgs


def commit(store: DigestStore, b: Built, now: dt.datetime, sent: bool) -> None:
    """После отправки — снимок и время. Тест: только «нулевой» снимок, если его ещё нет."""
    rec = store.rec(b.recipient.key)
    if sent:
        if b.asana_snap is not None:
            rec["asana"] = b.asana_snap
        if b.master_snap is not None:
            rec["master"] = b.master_snap
        if b.sales_snap is not None:
            rec["sales"] = b.sales_snap
        if b.amo_snap is not None:
            rec["amo"] = b.amo_snap
        # Следующее окно начинается с момента СБОРА данных (08:20), а не отправки (08:30):
        # иначе события между сбором и отправкой не попали бы ни в один дайджест.
        rec["last_sent"] = (b.built_at or now).isoformat()
    else:
        if "asana" not in rec and b.asana_snap is not None:
            rec["asana"] = b.asana_snap
        if "master" not in rec and b.master_snap is not None:
            rec["master"] = b.master_snap
        if "sales" not in rec and b.sales_snap is not None:
            rec["sales"] = b.sales_snap
        if "amo" not in rec and b.amo_snap is not None:
            rec["amo"] = b.amo_snap
    store.save()


# --- архив отправленных дайджестов (60 дней) ---------------------------------------------

LOG_DIR = pathlib.Path("data") / "digest_log"
LOG_DAYS = 60


def archive(b: Built, chat_id: int, kind: str) -> None:
    """Сохраняет отправленный дайджест и все данные к нему (WhatsApp, Asana, таблицы).

    kind: утро/вечер по расписанию («scheduled»), по кнопке («on_demand»), тест («test»).
    Файл: data/digest_log/2026-12-14_0820_alexander_scheduled_578077332.txt
    """
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        at = (b.built_at or dt.datetime.now(UTC)).astimezone(ZoneInfo("Asia/Dubai"))
        name = f"{at:%Y-%m-%d_%H%M}_{b.recipient.key}_{kind}_{chat_id}.txt"
        sent = html.unescape(re.sub(r"<[^>]+>", "", "\n\n".join(b.messages)))
        (LOG_DIR / name).write_text(
            f"Собран: {at:%d.%m.%Y %H:%M} (Дубай). Получатель: {b.recipient.name}. Тип: {kind}. Чат: {chat_id}\n\n"
            f"===== ЧТО ОТПРАВЛЕНО =====\n{sent}\n\n===== ДАННЫЕ =====\n{b.context}",
            encoding="utf-8",
        )
        cutoff = dt.datetime.now().timestamp() - LOG_DAYS * 86400
        for f in LOG_DIR.glob("*.txt"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        logging.exception("Дайджест: не удалось сохранить в архив")
