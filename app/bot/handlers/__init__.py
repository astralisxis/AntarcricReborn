"""Роутеры основного бота. Порядок важен: fallback подключается последним."""

from __future__ import annotations

from aiogram import Router

from app.bot.handlers import earn, fallback, profile, reviews, shop, start, support, topup, web_login

ROUTERS: tuple[Router, ...] = (
    web_login.router,
    start.router,
    shop.router,
    reviews.router,
    topup.router,
    profile.router,
    earn.router,
    support.router,
    fallback.router,
)

__all__ = ["ROUTERS"]
