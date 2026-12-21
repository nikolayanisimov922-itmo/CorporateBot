"""Логи: консоль (pm2) + logs/meetbot.log с ротацией 10 МБ × 5 (ТЗ, раздел 14)."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"


def setup_logging(log_path: str) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter(FORMAT)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except OSError:
        logging.exception("Не удалось открыть файл логов %s — пишу только в консоль", log_path)
    # aiogram пишет каждое обновление на INFO — это лишнее в файле.
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
