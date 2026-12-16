"""Bot topups keep RUB entry, native payments and website handoff connected.

Tests use a private SQLite database and an aiogram capture transport. No Telegram
or payment provider request leaves the process.
"""

from __future__ import annotations

import datetime as dt
import io
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerPreCheckoutQuery, CreateInvoiceLink, EditMessageMedia, EditMessageText, SendPhoto, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, PreCheckoutQuery, SuccessfulPayment, User as TgUser
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.bot.handlers import topup
    from app.config import settings
    from app.db import Base
    from app.models import Payment, User
    from app.services import payments, settings_store, topup_login


class CaptureSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected network stream")
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, CreateInvoiceLink):
            return "https://t.me/$local-test-invoice"
        if isinstance(method, SendMessage | SendPhoto):
            return Message(
                message_id=123,
                date=dt.datetime.now(dt.UTC),
                chat=Chat(id=method.chat_id, type="private"),
                text=getattr(method, "text", None),
                caption=getattr(method, "caption", None),
                photo=[PhotoSize(file_id="captured-photo", file_unique_id="photo", width=600, height=600)]
                if isinstance(method, SendPhoto) else None,
            )
        return True


class BotTopupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.session = self.sessions()
        await settings_store.ensure_defaults(self.session)
        self.user = User(tg_id=10001, username="alice")
        self.session.add(self.user)
        await self.session.commit()
        self.state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
        self.website = patch.multiple(
            settings, web_base_url="https://antarctic.cfd", bot_username="AntarStart_bot",
            stars_bot_username="AntarStart_bot", stars_bot_token="", bot_token="123456:LOCAL-TEST-TOKEN",
        )
        self.website.start()
        self.capture = CaptureSession()
        self.bot = Bot("123456:LOCAL-TEST-TOKEN", session=self.capture,
                       default=DefaultBotProperties(parse_mode="HTML"))

    async def asyncTearDown(self):
        await self.bot.session.close()
        self.website.stop()
        await self.session.close()
        await self.engine.dispose()

    def message(self, text=None, **kwargs):
        return Message(
            message_id=10,
            date=dt.datetime.now(dt.UTC),
            chat=Chat(id=self.user.tg_id, type="private"),
            from_user=TgUser(id=self.user.tg_id, is_bot=False, first_name="Alice"),
            text=text,
            **kwargs,
        ).as_(self.bot)

    def callback(self, data):
        return CallbackQuery(
            id="callback", chat_instance="test", data=data,
            from_user=TgUser(id=self.user.tg_id, is_bot=False, first_name="Alice"),
            message=self.message("Previous screen"),
        ).as_(self.bot)

    async def test_root_requests_rubles_and_explains_website_methods(self):
        with patch.object(topup.common, "answer_photo", new_callable=AsyncMock) as answer:
            await topup.open_topup(self.message("Пополнить баланс"), self.session, self.user, self.state)
        self.state.set_state.assert_awaited_once_with(topup.TopupStates.amount)
        caption = answer.await_args.args[2]
        self.assertIn("руб", caption.lower())
        self.assertIn("СБП", caption)
        self.assertIn("https://antarctic.cfd", caption)

    async def test_entered_amount_returns_three_payment_buttons(self):
        with patch.object(topup.common, "answer", new_callable=AsyncMock) as answer:
            await topup.enter_amount(self.message("350,50"), self.session, self.user, self.state)
        self.state.clear.assert_awaited_once()
        caption, keyboard = answer.await_args.args[1:3]
        self.assertIn("350", caption)
        self.assertEqual([len(row) for row in keyboard.inline_keyboard], [1, 1, 1])
        stars, ton, website = [row[0] for row in keyboard.inline_keyboard]
        self.assertEqual(stars.callback_data, "tp:p:stars:35050")
        self.assertEqual(ton.callback_data, "tp:p:ton:35050")
        self.assertTrue(website.url.startswith("https://"))
        self.assertIn("/auth/", website.url)
        self.assertNotIn(str(self.user.tg_id), website.url)
        self.assertIsNone(website.callback_data)
        token = parse_qs(urlsplit(website.url).query)["token"][0]
        await self.session.commit()
        linked_user, amount = await topup_login.consume(self.session, token)
        self.assertEqual(linked_user.id, self.user.id)
        self.assertEqual(amount, 35050)
        await self.session.commit()
        with self.assertRaises(topup_login.LoginError):
            await topup_login.consume(self.session, token)

    async def test_website_link_is_durable_before_telegram_delivery(self):
        link = None

        async def interrupted_delivery(message, text, keyboard):
            nonlocal link
            link = keyboard.inline_keyboard[-1][0].url
            raise RuntimeError("Telegram delivery interrupted")

        with patch.object(topup.common, "answer", side_effect=interrupted_delivery):
            with self.assertRaisesRegex(RuntimeError, "delivery interrupted"):
                await topup.enter_amount(self.message("130"), self.session, self.user, self.state)
        # DbSessionMiddleware rolls back a failed handler. A link already handed
        # to the Telegram transport must remain redeemable after this rollback.
        await self.session.rollback()
        token = parse_qs(urlsplit(link).query)["token"][0]
        async with self.sessions() as session:
            linked_user, amount = await topup_login.consume(session, token)
            self.assertEqual(linked_user.tg_id, 10001)
            self.assertEqual(amount, 13000)

    async def test_stale_external_provider_buttons_cannot_create_bot_invoices(self):
        for provider in ("cryptobot", "xrocket", "platega"):
            with self.subTest(provider=provider):
                with patch.object(topup.common, "edit", new_callable=AsyncMock):
                    await topup.pick_method(
                        self.callback(f"tp:p:{provider}:10000"), self.session, self.user, self.state
                    )
                count = await self.session.scalar(select(func.count()).select_from(Payment))
                self.assertEqual(count, 0)

    async def test_ton_details_and_qr_are_sent_as_one_photo(self):
        wallet = "EQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAM9c"
        comment = "antarctic-test-comment"
        payment = Payment(
            id=123, user_id=self.user.id, provider="ton", amount=10000,
            invoice_url=f"ton://transfer/{wallet}?amount=500000000&text={comment}",
            raw={"invoice": {"wallet": wallet, "comment": comment, "amount_nano": 500000000}},
        )
        calc = payments.Quote("ton", 10000, "TON", Decimal("0.5"), rate=Decimal("200"))
        with patch.object(payments, "create", new_callable=AsyncMock, return_value=(payment, calc)) as create:
            await topup.pick_method(self.callback("tp:p:ton:10000"), self.session, self.user, self.state)
        self.assertEqual(create.await_args.kwargs.get("channel"), "bot")
        photos = [call for call in self.capture.calls if isinstance(call, SendPhoto | EditMessageMedia)]
        self.assertEqual(len(photos), 1)
        photo = photos[0]
        caption = photo.media.caption if isinstance(photo, EditMessageMedia) else photo.caption
        picture = photo.media.media if isinstance(photo, EditMessageMedia) else photo.photo
        self.assertIn(wallet, caption)
        self.assertIn(comment, caption)
        self.assertIn("0.5 TON", caption)
        self.assertRegex(caption.lower(), r"без .*комментария.*не будет зачислен")
        with Image.open(io.BytesIO(picture.data)) as qr:
            qr.verify()

    async def test_stars_selection_shows_quote_and_native_payment_link(self):
        await settings_store.set_value(self.session, "topup.stars_rub_per_star", "2")
        await topup.pick_method(self.callback("tp:p:stars:10000"), self.session, self.user, self.state)
        invoices = [call for call in self.capture.calls if isinstance(call, CreateInvoiceLink)]
        self.assertEqual(len(invoices), 1)
        self.assertEqual(invoices[0].currency, "XTR")
        self.assertEqual(invoices[0].provider_token, "")
        self.assertEqual(invoices[0].prices[0].amount, 50)
        quote = [call for call in self.capture.calls if isinstance(call, SendMessage | EditMessageText)][-1]
        self.assertIn("100", quote.text)
        self.assertIn("50", quote.text)
        pay_links = [button.url for row in quote.reply_markup.inline_keyboard for button in row
                     if button.url == "https://t.me/$local-test-invoice"]
        self.assertEqual(len(pay_links), 1)

    async def test_stars_checkout_validates_sum_and_successful_update_credits_once(self):
        await settings_store.set_value(self.session, "topup.stars_rub_per_star", "2")
        payment, calc = await payments.create(self.session, self.user, "stars", 10000, channel="bot")
        await self.session.commit()
        payload = payments.stars_payload(payment)
        for total, expected in ((49, False), (50, True)):
            query = PreCheckoutQuery(
                id=f"checkout-{total}", from_user=self.message().from_user,
                currency="XTR", total_amount=total, invoice_payload=payload,
            ).as_(self.bot)
            await topup.stars_checkout(query, self.session, self.user)
            response = self.capture.calls[-1]
            self.assertIsInstance(response, AnswerPreCheckoutQuery)
            self.assertEqual(response.ok, expected)
        self.assertEqual(calc.charge, Decimal("50"))
        self.assertEqual(self.user.balance, 0)
        paid_message = self.message(successful_payment=SuccessfulPayment(
            currency="XTR", total_amount=50, invoice_payload=payload,
            telegram_payment_charge_id="local-test-charge", provider_payment_charge_id="",
        ))
        await topup.stars_paid(paid_message, self.session, self.user)
        await topup.stars_paid(paid_message, self.session, self.user)
        await self.session.refresh(self.user)
        self.assertEqual(self.user.balance, 10000)
        self.assertEqual(self.user.total_topup, 10000)
        confirmations = [call for call in self.capture.calls
                         if isinstance(call, SendMessage) and "Баланс пополнен" in call.text]
        self.assertEqual(len(confirmations), 1)

    async def test_failed_telegram_invoice_link_closes_payment_and_restores_choices(self):
        await settings_store.set_value(self.session, "topup.stars_rub_per_star", "2")
        error = TelegramNetworkError(method=CreateInvoiceLink(
            title="test", description="test", payload="test", currency="XTR", prices=[]
        ), message="simulated network outage")
        with patch.object(self.bot, "create_invoice_link", new_callable=AsyncMock, side_effect=error):
            await topup.pick_method(self.callback("tp:p:stars:10000"), self.session, self.user, self.state)
        invoice = await self.session.scalar(select(Payment))
        self.assertEqual(invoice.status, "failed")
        response = [call for call in self.capture.calls if isinstance(call, EditMessageText)][-1]
        self.assertIn("Не удалось", response.text)
        self.assertEqual(len(response.reply_markup.inline_keyboard), 3)

    async def test_verified_payment_survives_telegram_delivery_failure(self):
        payment = Payment(user_id=self.user.id, provider="ton", amount=13000,
                          status="pending", asset="TON")
        self.session.add(payment)
        await self.session.commit()
        payment_id, user_id = payment.id, self.user.id

        async def verified_paid(session, invoice):
            return await payments.mark_paid(session, invoice)

        with patch.object(payments, "refresh", side_effect=verified_paid), \
                patch.object(topup.common, "edit", side_effect=RuntimeError("Telegram unavailable")):
            with self.assertRaisesRegex(RuntimeError, "Telegram unavailable"):
                await topup.check_invoice(self.callback(f"tp:c:{payment_id}"), self.session, self.user)
        await self.session.rollback()
        async with self.sessions() as session:
            self.assertEqual((await session.get(Payment, payment_id)).status, "paid")
            self.assertEqual((await session.get(User, user_id)).balance, 13000)


if __name__ == "__main__":
    unittest.main()
