from __future__ import annotations

from aiogram import Router

from meetbot.handlers import admin, menu


def setup_routers() -> Router:
    root = Router()
    root.include_router(admin.build_router())  # /status — раньше меню, чтобы не попасть в «вопрос»
    root.include_router(menu.build_router())
    return root
