"""Сборка всех роутеров бота в один."""
from aiogram import Router

from app.handlers import (
    absence,
    agreements,
    amo,
    asana_assistant,
    billing,
    blackbox,
    broadcast,
    digest,
    expenses,
    knowledge,
    management,
    meetings,
    menu,
    reimburse,
    scenario,
    vacation,
    wa_monitor,
)


def setup_routers() -> Router:
    router = Router()
    # Роутеры с FSM-состояниями — раньше меню: в своём режиме они
    # перехватывают сообщения, а fallback меню их не трогает.
    router.include_router(knowledge.router)
    router.include_router(broadcast.router)
    router.include_router(expenses.router)
    router.include_router(management.router)
    router.include_router(agreements.router)
    router.include_router(blackbox.router)
    router.include_router(absence.router)
    router.include_router(vacation.router)
    router.include_router(billing.router)
    router.include_router(reimburse.router)
    router.include_router(meetings.router)
    router.include_router(wa_monitor.router)
    router.include_router(digest.router)
    router.include_router(asana_assistant.router)
    router.include_router(scenario.router)
    router.include_router(amo.router)
    router.include_router(menu.router)
    return router
