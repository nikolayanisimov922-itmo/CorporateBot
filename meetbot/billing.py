"""Учёт расходов бота встреч на Claude: data/meetbot_billing.json.

Свой файл, а не data/billing.json корпоративного бота: два процесса, пишущие в один файл,
затирали бы друг другу цифры. Корпоративный бот читает этот файл и учитывает траты бота
встреч в «💰 Баланс» (app/billing.py: meetbot_spent_since).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import pathlib

from app.billing import _cost_usd, is_out_of_credit

LEDGER = pathlib.Path("data") / "meetbot_billing.json"
KEEP_DAYS = 120

log = logging.getLogger(__name__)


class MeetBilling:
    """Совместим с ClaudeAnswerer(billing=...): record_usage и on_api_error."""

    def __init__(self, path: pathlib.Path = LEDGER, on_out_of_credit=None) -> None:
        self.path = path
        self.on_out_of_credit = on_out_of_credit  # async callable(text) — сообщение админу

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"entries": []}

    async def record_usage(self, model: str, usage) -> None:
        data = self._load()
        now = dt.datetime.now()
        cutoff = (now - dt.timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
        entries = [e for e in data.get("entries", []) if e.get("ts", "") >= cutoff]
        entries.append({"ts": now.isoformat(timespec="seconds"), "model": model,
                        "usd": round(_cost_usd(model, usage), 6)})
        data["entries"] = entries
        try:
            self.path.parent.mkdir(exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            log.exception("Не удалось записать %s", self.path)

    async def on_api_error(self, err: Exception) -> None:
        if is_out_of_credit(err) and self.on_out_of_credit:
            await self.on_out_of_credit("🔴 Бот встреч: деньги на Claude закончились — summary, "
                                        "договорённости и ответы на вопросы не работают. "
                                        "Пополните баланс: console.anthropic.com → Billing.")

    def spent(self, days: int = 30) -> float:
        cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
        return sum(e.get("usd", 0) for e in self._load().get("entries", []) if e.get("ts", "") >= cutoff)
