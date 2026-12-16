"""Explicit approval of a website login in the user's private bot chat."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.models import User
from app.services import telegram_login

router = Router(name="web_login")


async def show_login(message: Message, session: AsyncSession, user: User, code: str) -> None:
    if message.chat.type != "private":
        await message.answer("Для входа на сайт откройте личный чат с ботом.")
        return
    try:
        challenge = await telegram_login.claim(session, code, user)
        await session.commit()
    except telegram_login.LoginError as exc:
        await session.rollback()
        await message.answer(texts.esc(str(exc)))
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Подтвердить вход", callback_data=f"web_login:yes:{challenge.id}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"web_login:no:{challenge.id}"),
    ]])
    await message.answer(
        "<b>Вход на сайт Antarctic</b>\n\n"
        f"Сайт: <b>{texts.esc(challenge.site_host)}</b>\n"
        f"Одноразовый код: <code>{texts.esc(code.upper())}</code>\n\n"
        "Сверьте код со страницей в браузере. Подтверждайте только вход, "
        "который вы начали сами. Код действует 5 минут.\n\n"
        "После подтверждения вернитесь в исходную вкладку сайта — кабинет откроется автоматически.",
        reply_markup=keyboard,
    )


@router.message(F.chat.type == "private", F.text.regexp(r"^[A-Fa-f0-9]{24}$"))
async def manual_code(message: Message, session: AsyncSession, user: User) -> None:
    await show_login(message, session, user, message.text or "")


@router.callback_query(F.data.startswith("web_login:"))
async def confirm_login(callback: CallbackQuery, session: AsyncSession, user: User) -> None:
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("yes", "no") or not parts[2].isdigit():
        await callback.answer("Некорректный запрос входа.", show_alert=True)
        return
    approve = parts[1] == "yes"
    try:
        await telegram_login.decide(session, int(parts[2]), user, approve=approve)
        await session.commit()
    except telegram_login.LoginError as exc:
        await session.rollback()
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Вход подтверждён" if approve else "Вход отменён")
    await callback.message.edit_text(
        "<b>Вход подтверждён.</b>\nВернитесь в исходную вкладку сайта. "
        "Кабинет откроется автоматически. Повторно использовать код нельзя."
        if approve else
        "<b>Вход отменён.</b>\nОдноразовый код больше не действует.",
        reply_markup=None,
    )
