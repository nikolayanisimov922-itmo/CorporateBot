from __future__ import annotations

from aiogram import Router

from meetbot.handlers import admin, check, menu, qa, subscriber, tasks


def setup_routers() -> Router:
    root = Router()
    root.include_router(admin.build_router())  # /status — раньше меню, чтобы не попасть в «вопрос»
    root.include_router(tasks.build_router())
    root.include_router(check.build_router())
    root.include_router(qa.build_router())
    root.include_router(menu.build_router())
    root.include_router(subscriber.build_router())
    return root
