"""Dedicated Telegram Stars checkout bot sharing the store's accounts and balance.

Run ``python -m app.bot.stars_main`` or ``scripts\\stars.cmd``. The main shop
creates invoice links with this bot's token; this process receives checkout and
successful-payment updates and settles them through the shared payment service.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import db
from app.bot import common
from app.bot.handlers.topup import stars_checkout, stars_paid
from app.bot.main import build_bot, on_error, with_retry
from app.bot.middlewares import DbSessionMiddleware, UserMiddleware
from app.bot.payment_support import payment_support
from app.config import settings
from app.db import session_scope
from app.enums import LogSection
from app.logging_setup import setup_logging
from app.process_lock import singleton
from app.services import settings_store
from app.services.events import log_event

log = logging.getLogger("stars.bot")

COMMANDS = [
    BotCommand(command="start", description="Оплата звёздами Antarctic"),
    BotCommand(command="paysupport", description="Помощь с оплатой"),
]


async def start(message: Message) -> None:
    rows = []
    if settings.bot_username.strip():
        rows.append([InlineKeyboardButton(text="Открыть магазин", url=settings.bot_link)])
    else:
        rows.append([InlineKeyboardButton(text="Открыть магазин", url=f"{settings.web_base_url.rstrip('/')}/shop")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    await common.answer(
        message,
        "<b>Оплата звёздами Antarctic</b>\n\n"
        "Выберите пополнение и сумму в основном боте магазина, затем нажмите "
        "«Оплатить звёздами». Ссылка откроет счёт здесь. После оплаты баланс "
        "магазина пополнится автоматически.\n\n"
        "Если нужна помощь с платежом, отправьте /paysupport.",
        keyboard,
    )


async def return_to_store(callback: CallbackQuery) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await start(callback.message)


def build_dispatcher() -> Dispatcher:
    """Build independent routers; the shop's router stays attached to its dispatcher."""
    dp = Dispatcher()
    dp.update.outer_middleware(DbSessionMiddleware())
    dp.update.outer_middleware(UserMiddleware())
    router = Router(name="stars-checkout")
    router.pre_checkout_query.register(stars_checkout)
    router.message.register(stars_paid, F.successful_payment)
    router.message.register(start, CommandStart())
    router.message.register(payment_support, Command("paysupport"))
    router.callback_query.register(return_to_store, F.data.in_({"sh:root", "pr:root"}))
    dp.include_router(router)
    dp.errors.register(on_error)
    return dp


async def check_identity(bot: Bot) -> None:
    me = await with_retry("проверка токена Stars", bot.get_me)
    if me is None:
        raise RuntimeError("Не удалось проверить платёжного бота Stars. Polling не запущен.")
    expected = settings.stars_bot_username.lstrip("@").lower()
    if not expected or not me.username or me.username.lower() != expected:
        raise RuntimeError(
            "STARS_BOT_TOKEN принадлежит другому боту: "
            f"ожидался @{settings.stars_bot_username.lstrip('@')}, получен @{me.username or 'unknown'}."
        )
    log.info("платёжный бот @%s (id %s) проверен", me.username, me.id)


async def run() -> None:
    setup_logging("stars")
    if not settings.stars_bot_token:
        log.error("STARS_BOT_TOKEN не задан — платёжный бот Stars не запущен")
        return
    if settings.stars_bot_token == settings.bot_token:
        log.info("Stars обслуживает основной бот: отдельный polling не требуется")
        return

    bot = build_bot(settings.stars_bot_token)
    started = False
    try:
        await check_identity(bot)
        if settings.db_auto_create:
            await db.create_all()
        async with session_scope() as session:
            await settings_store.ensure_defaults(session)
        dp = build_dispatcher()
        await with_retry("команды Stars", lambda: bot.set_my_commands(COMMANDS))
        await log_event(LogSection.SYSTEM, "stars_bot_started")
        started = True
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        try:
            if started:
                await log_event(LogSection.SYSTEM, "stars_bot_stopped")
        finally:
            await bot.session.close()
            await db.dispose()


def main() -> None:
    with singleton("telegram-stars") as acquired:
        if not acquired:
            log.error("платёжный бот Stars уже запущен; второй polling остановлен")
            return
        try:
            asyncio.run(run())
        except (KeyboardInterrupt, SystemExit):
            log.info("остановлен вручную")


if __name__ == "__main__":
    main()
