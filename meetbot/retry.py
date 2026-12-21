"""Повторы запросов к внешним API (ТЗ, раздел 14).

Коды 429, 500, 502, 503 и сетевые сбои повторяем до 3 раз с паузами 5, 15 и 30 секунд.
При 429 ждём столько, сколько просит сервер (Retry-After), если это дольше.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")

RETRY_STATUSES = {429, 500, 502, 503}
DELAYS = (5, 15, 30)

log = logging.getLogger(__name__)


class ApiError(Exception):
    """Ошибка внешнего API. status=0 — сеть/таймаут."""

    def __init__(self, source: str, status: int, message: str, retry_after: float | None = None) -> None:
        super().__init__(f"{source}: HTTP {status}: {message}" if status else f"{source}: {message}")
        self.source = source
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status == 0 or self.status in RETRY_STATUSES


def parse_retry_after(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


async def with_retries(call: Callable[[], Awaitable[T]], what: str = "") -> T:
    """Вызывает call(); при временной ошибке ждёт 5/15/30 с и пробует снова."""
    for attempt in range(len(DELAYS) + 1):
        try:
            return await call()
        except ApiError as err:
            if not err.retryable or attempt == len(DELAYS):
                raise
            wait = max(DELAYS[attempt], err.retry_after or 0)
            log.warning("%s: %s — повтор %d через %.0f с", what or err.source, err, attempt + 1, wait)
            await asyncio.sleep(wait)
    raise AssertionError("unreachable")
