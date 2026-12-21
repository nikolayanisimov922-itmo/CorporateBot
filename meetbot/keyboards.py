"""Кнопки бота встреч (ТЗ, раздел 12)."""
from __future__ import annotations

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

BTN_TASKS = "📝 Поставить задачи"
BTN_CHECK = "✅ Проверить договорённости"
BTN_QUESTION = "❓ Вопрос по встрече"
BTN_RECENT = "🗓 Последние встречи"
MAIN_BUTTONS = (BTN_TASKS, BTN_CHECK, BTN_QUESTION, BTN_RECENT)


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_TASKS), KeyboardButton(text=BTN_CHECK)],
            [KeyboardButton(text=BTN_QUESTION), KeyboardButton(text=BTN_RECENT)],
        ],
        resize_keyboard=True,
    )
