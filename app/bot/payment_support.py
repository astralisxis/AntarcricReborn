"""Payment support shared by the shop and the dedicated Stars bot."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot import common
from app.config import settings


async def payment_support(message: Message) -> None:
    support_url = (
        settings.support_bot_link if settings.support_bot_username.strip()
        else f"{settings.web_base_url.rstrip('/')}/support"
    )
    await common.answer(
        message,
        "<b>Помощь с оплатой</b>\n\n"
        "Напишите в поддержку: укажите ваш Telegram ID, сумму и дату платежа. "
        "Если звёзды списались, приложите квитанцию Telegram.",
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Связаться с поддержкой", url=support_url),
        ]]),
    )
