"""Offline smoke test for the Telegram website login handshake.

The test uses a temporary SQLite database, the real bot dispatcher and the real
FastAPI application. Telegram requests are handled by a small aiogram session
stub, so this command never contacts Telegram or changes ``data/shop.db``.

    .venv/Scripts/python.exe -m app.tools.telegram_login_smoke
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="antarctic-telegram-login-") as directory:
        database = Path(directory) / "login.db"
        os.environ.update(
            {
                "ENV": "local",
                "DATABASE_URL": f"sqlite+aiosqlite:///{database.as_posix()}",
                "DB_AUTO_CREATE": "true",
                "BOT_USERNAME": "test_shop_bot",
                "BOT_TOKEN": "dummy",
                "WEB_SECRET": "test-web-secret",
                "WEB_BASE_URL": "https://testserver",
            }
        )

        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties
        from aiogram.client.session.base import BaseSession
        from aiogram.enums import ParseMode
        from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage, TelegramMethod
        from aiogram.types import CallbackQuery, Chat, Message, Update, User as TgUser
        from app import db
        from app.bot.main import build_dispatcher

        fixed_now = datetime.now(timezone.utc)

        class FakeSession(BaseSession):
            """Transport that records bot messages and performs no network IO."""

            def __init__(self) -> None:
                super().__init__()
                self.calls: list[tuple[str, TelegramMethod[Any]]] = []
                self.messages: list[Message] = []
                self.message_id = 100

            async def close(self) -> None:
                return None

            async def stream_content(self, *args: Any, **kwargs: Any):
                raise AssertionError("Telegram media must not be requested in this smoke test")
                yield b""

            async def make_request(
                self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
            ) -> Any:
                self.calls.append((type(method).__name__, method))
                if isinstance(method, GetMe):
                    return TgUser(
                        id=999999,
                        is_bot=True,
                        first_name="Test bot",
                        username="test_shop_bot",
                    )
                if isinstance(method, SendMessage):
                    self.message_id += 1
                    sent = Message(
                        message_id=self.message_id,
                        date=fixed_now,
                        chat=Chat(id=int(method.chat_id), type="private"),
                        text=method.text,
                        reply_markup=method.reply_markup,
                    )
                    self.messages.append(sent)
                    return sent
                if isinstance(method, EditMessageText):
                    return Message(
                        message_id=int(method.message_id or 0),
                        date=fixed_now,
                        chat=Chat(id=int(method.chat_id or 0), type="private"),
                        text=method.text,
                        reply_markup=method.reply_markup,
                    )
                if isinstance(method, AnswerCallbackQuery):
                    return True
                raise AssertionError(f"Unexpected bot request: {type(method).__name__}")

        def check(condition: bool, message: str) -> None:
            if not condition:
                raise AssertionError(message)

        def user(tg_id: int) -> TgUser:
            return TgUser(id=tg_id, is_bot=False, first_name="Smoke", username="smoke_user")

        def message_update(tg: TgUser, text: str, update_id: int) -> Update:
            return Update(
                update_id=update_id,
                message=Message(
                    message_id=update_id,
                    date=fixed_now,
                    chat=Chat(id=tg.id, type="private"),
                    from_user=tg,
                    text=text,
                ),
            )

        def callback_update(tg: TgUser, message: Message, data: str, update_id: int) -> Update:
            return Update(
                update_id=update_id,
                callback_query=CallbackQuery(
                    id=str(update_id),
                    from_user=tg,
                    chat_instance="telegram-login-smoke",
                    data=data,
                    message=message,
                ),
            )

        fake = FakeSession()
        bot = Bot(
            token="123456:SMOKE-ONLY",
            session=fake,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        dispatcher = build_dispatcher()
        telegram_user = user(700001)

        try:
            import httpx

            from app.web.main import app

            await db.create_all()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as browser:
                started = await browser.post(
                    "/auth/telegram/start", headers={"Origin": "https://testserver"}
                )
                check(started.status_code == 200, f"start returned {started.status_code}")
                payload = started.json()
                code = payload["code"]
                check(re.fullmatch(r"[A-F0-9]{24}", code) is not None, "invalid code format")

                await dispatcher.feed_update(
                    bot, message_update(telegram_user, f"/start auth_{code}", 1)
                )
                status = await browser.get("/auth/telegram/status")
                check(status.json() == {"status": "claimed"}, "code was not claimed")
                stale_cookie = browser.cookies.get("web_session")
                check(
                    (await browser.post("/auth/telegram/finish")).status_code == 401,
                    "finish authorized before confirmation",
                )

                confirmation = fake.messages[-1]
                check(code in (confirmation.text or ""), "confirmation did not display code")
                check(confirmation.reply_markup is not None, "confirmation has no buttons")
                approve_data = confirmation.reply_markup.inline_keyboard[0][0].callback_data
                check(
                    re.fullmatch(r"web_login:yes:\d+", approve_data or "") is not None,
                    "confirmation has no approval callback",
                )

                await dispatcher.feed_update(
                    bot,
                    callback_update(telegram_user, confirmation, approve_data, 2),
                )
                check(
                    (await browser.get("/auth/telegram/status")).json()
                    == {"status": "approved"},
                    "confirmation did not approve code",
                )
                finished = await browser.post(
                    "/auth/telegram/finish", headers={"Origin": "https://testserver"}
                )
                check(finished.status_code == 200, f"finish returned {finished.status_code}")
                me = await browser.get("/api/me")
                check(me.json().get("authenticated") is True, "browser is not authenticated")
                check(
                    me.json().get("username") == telegram_user.username,
                    "login opened a different user's account",
                )
                check(
                    (await browser.get("/auth/telegram/status")).status_code == 401,
                    "consumed code remains visible",
                )

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://testserver"
                ) as replay:
                    replay.headers["Cookie"] = f"web_session={stale_cookie}"
                    check(
                        (await replay.post("/auth/telegram/finish")).status_code == 401,
                        "old browser cookie replay succeeded",
                    )

                # A fresh browser session must remain unauthenticated after
                # rejecting an otherwise valid confirmation in the bot.
                browser.cookies.clear()
                second = await browser.post(
                    "/auth/telegram/start", headers={"Origin": "https://testserver"}
                )
                check(second.status_code == 200, "second challenge did not start")
                second_code = second.json()["code"]
                await dispatcher.feed_update(
                    bot, message_update(telegram_user, f"/start auth_{second_code}", 3)
                )
                second_confirmation = fake.messages[-1]
                check(
                    second_code in (second_confirmation.text or ""),
                    "second confirmation did not display code",
                )
                check(second_confirmation.reply_markup is not None, "cancel button is missing")
                deny_data = second_confirmation.reply_markup.inline_keyboard[0][1].callback_data
                check(
                    re.fullmatch(r"web_login:no:\d+", deny_data or "") is not None,
                    "confirmation has no cancel callback",
                )
                await dispatcher.feed_update(
                    bot,
                    callback_update(telegram_user, second_confirmation, deny_data, 4),
                )
                check(
                    (await browser.get("/auth/telegram/status")).json()
                    == {"status": "denied"},
                    "cancel did not deny code",
                )
                check(
                    (await browser.post("/auth/telegram/finish")).status_code == 401,
                    "denied code authorized browser",
                )
                check(
                    (await browser.get("/api/me")).json().get("authenticated") is False,
                    "cancelled login created an authenticated session",
                )
        finally:
            await dispatcher.storage.close()
            await bot.session.close()
            await db.dispose()
    print("PASS telegram login start/claim/confirm/consume/replay/cancel")


if __name__ == "__main__":
    asyncio.run(main())
