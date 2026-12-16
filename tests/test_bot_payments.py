"""Payment boundary tests: durable Stars receipts and verified native TON."""
from __future__ import annotations

import copy
import datetime as dt
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.db import Base
    from app.enums import PaymentStatus
    from app.integrations import ton
    from app.models import BalanceTx, Payment, PaymentReceipt, Setting, User
    from app.services import payments

WALLET = "UQAC3i8Ntz0PSI2Y6bAY5XQK2iQ_PiGfjnmpb4STma7Xe_Bh"


class BotPaymentsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="antarctic-payments-")
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.directory.name).as_posix()}/payments.db")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions.begin() as session:
            self.alice, self.bob = User(tg_id=10001), User(tg_id=10002)
            session.add_all([self.alice, self.bob, Setting(key="topup.stars_rub_per_star", value="0.8125"),
                             Setting(key="topup.ton_wallet", value=WALLET),
                             Setting(key="topup.ton_rub_rate", value="200")])
        self.token_patch = patch.object(payments.settings, "stars_bot_token", "12345:test-only")
        self.token_patch.start()

    async def asyncTearDown(self):
        self.token_patch.stop()
        await self.engine.dispose()
        self.directory.cleanup()

    async def create(self, provider="stars", amount=13000):
        async with self.sessions.begin() as session:
            alice = await session.get(User, self.alice.id)
            return await payments.create(session, alice, provider, amount, channel="bot")

    async def test_fixed_stars_quote_and_integer_display(self):
        payment, quote = await self.create()
        self.assertEqual(quote.charge, Decimal("160"))
        self.assertEqual(quote.charge_text, "160 XTR")
        self.assertTrue(payments.stars_payload(payment).startswith("stars:"))
        self.assertEqual((await self.create(amount=13001))[1].charge, Decimal("161"))

    async def test_channel_rejects_forged_providers(self):
        async with self.sessions.begin() as session:
            methods = await payments.methods(session, channel="web")
            self.assertTrue({m.provider for m in methods}.isdisjoint({"ton", "stars"}))
            user = await session.get(User, self.alice.id)
            with self.assertRaises(payments.PaymentError):
                await payments.create(session, user, "stars", 13000, channel="web")
            with self.assertRaises(payments.PaymentError):
                await payments.create(session, user, "cryptobot", 13000, channel="bot")

    async def test_stars_checkout_validates_identity_sum_currency_and_expiry(self):
        payment, quote = await self.create()
        payload = payments.stars_payload(payment)
        async with self.sessions.begin() as session:
            for user_id, currency, amount in [(self.bob.id, "XTR", 160), (self.alice.id, "RUB", 160),
                                              (self.alice.id, "XTR", 159)]:
                user = await session.get(User, user_id)
                with self.assertRaises(payments.PaymentError):
                    await payments.validate_stars_checkout(session, user, payload, currency, amount)
            user = await session.get(User, self.alice.id)
            invoice = await session.get(Payment, payment.id)
            invoice.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
            with self.assertRaises(payments.PaymentError):
                await payments.validate_stars_checkout(session, user, payload, "XTR", 160)

    async def test_stars_success_after_expiry_is_credited_once_despite_restrictions(self):
        payment, _ = await self.create()
        payload = payments.stars_payload(payment)
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            await payments.validate_stars_checkout(session, user, payload, "XTR", 160)
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            invoice = await session.get(Payment, payment.id)
            await payments.mark_expired(session, invoice)
            user.restrict_topup, user.is_banned = True, True
            result = await payments.complete_stars(session, user, payload, "XTR", 160, "telegram-charge-1")
            self.assertEqual(result.amount, 13000)
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            self.assertIsNone(await payments.complete_stars(session, user, payload, "XTR", 160, "telegram-charge-1"))
            self.assertEqual(user.balance, 13000)
            self.assertEqual(await session.scalar(select(func.count()).select_from(BalanceTx)), 1)

    async def test_stars_checkout_cannot_approve_two_debits(self):
        payment, _ = await self.create()
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            await payments.validate_stars_checkout(session, user, payments.stars_payload(payment), "XTR", 160)
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            with self.assertRaises(payments.PaymentError):
                await payments.validate_stars_checkout(session, user, payments.stars_payload(payment), "XTR", 160)

    async def test_stars_transaction_cannot_fund_two_invoices(self):
        first, _ = await self.create()
        second, _ = await self.create()
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            await payments.complete_stars(session, user, payments.stars_payload(first), "XTR", 160, "one-charge")
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            with self.assertRaises(payments.PaymentError):
                await payments.complete_stars(session, user, payments.stars_payload(second), "XTR", 160, "one-charge")
            self.assertEqual(user.balance, 13000)

    async def test_receipt_rolls_back_with_balance_and_retry_can_credit(self):
        payment, _ = await self.create()
        payload = payments.stars_payload(payment)
        with self.assertRaisesRegex(RuntimeError, "forced rollback"):
            async with self.sessions.begin() as session:
                user = await session.get(User, self.alice.id)
                await payments.complete_stars(session, user, payload, "XTR", 160, "rollback-charge")
                raise RuntimeError("forced rollback")
        async with self.sessions.begin() as session:
            user = await session.get(User, self.alice.id)
            self.assertEqual(user.balance, 0)
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentReceipt)), 0)
            result = await payments.complete_stars(session, user, payload, "XTR", 160, "rollback-charge")
            self.assertEqual(result.amount, 13000)

    def transfer(self, payment, *, transaction_id="a" * 64):
        invoice = payment.raw["invoice"]
        return {"hash": transaction_id, "lt": 12345, "success": True, "aborted": False,
                "utime": int(payment.created_at.replace(tzinfo=dt.UTC).timestamp()) + 1,
                "account": {"address": ton.raw_address(WALLET)},
                "in_msg": {"msg_type": "int_msg", "bounced": False, "value": invoice["amount_nano"],
                           "destination": {"address": ton.raw_address(WALLET)},
                           "decoded_op_name": "text_comment", "decoded_body": {"text": invoice["comment"]}}}

    async def test_ton_wallet_and_comment_are_frozen_into_quote(self):
        payment, quote = await self.create("ton", 13000)
        self.assertEqual(quote.charge, Decimal("0.65"))
        self.assertEqual(payment.raw["invoice"]["amount_nano"], 650000000)
        self.assertIn("amount=650000000", payment.invoice_url)
        self.assertIn(payment.raw["invoice"]["comment"], payment.invoice_url)
        self.assertEqual(ton.raw_address(WALLET), "0:02de2f0db73d0f488d98e9b018e5740ada243f3e219f8e79a96f849399aed77b")
        with self.assertRaises(ValueError):
            ton.raw_address(WALLET[:-1] + "X")

    async def test_ton_checker_rejects_bad_transfers(self):
        payment, _ = await self.create("ton")
        good = self.transfer(payment)
        invoice = payment.raw["invoice"]
        args = dict(wallet=WALLET, comment=invoice["comment"], amount_nano=invoice["amount_nano"],
                    since=int(payment.created_at.replace(tzinfo=dt.UTC).timestamp()),
                    until=int(payment.expires_at.timestamp()))
        self.assertTrue(ton.matching_transfer(good, **args))
        for change in [lambda x: x.update(success=False), lambda x: x.update(aborted=True),
                       lambda x: x["in_msg"].update(bounced=True),
                       lambda x: x["in_msg"].update(value=1),
                       lambda x: x["in_msg"]["decoded_body"].update(text="wrong-comment"),
                       lambda x: x["in_msg"]["destination"].update(address="0:" + "0" * 64),
                       lambda x: x.update(utime=args["until"] + 1)]:
            bad = copy.deepcopy(good)
            change(bad)
            self.assertFalse(ton.matching_transfer(bad, **args))

    async def test_ton_refresh_credits_before_deadline_transfer_once(self):
        payment, _ = await self.create("ton")
        transaction = self.transfer(payment)
        with patch.object(ton, "_get", AsyncMock(return_value={"transactions": [transaction]})):
            async with self.sessions.begin() as session:
                invoice = await session.get(Payment, payment.id)
                await payments.cancel(session, invoice)
                item = await payments.refresh(session, invoice)
                self.assertEqual(item.amount, 13000)
            async with self.sessions.begin() as session:
                invoice = await session.get(Payment, payment.id)
                self.assertIsNone(await payments.refresh(session, invoice))
                user = await session.get(User, self.alice.id)
                self.assertEqual(user.balance, 13000)

    async def test_ton_stale_transaction_cannot_be_replayed(self):
        payment, _ = await self.create("ton")
        transaction = self.transfer(payment)
        async with self.sessions.begin() as session:
            invoice = await session.get(Payment, payment.id)
            await payments.mark_expired(session, invoice)
            session.add(PaymentReceipt(provider="ton", transaction_id=transaction["hash"], payment_id=payment.id))
        other, _ = await self.create("ton")
        replay = self.transfer(other)
        with patch.object(ton, "_get", AsyncMock(return_value={"transactions": [replay]})):
            async with self.sessions.begin() as session:
                invoice = await session.get(Payment, other.id)
                with self.assertRaises(payments.PaymentError):
                    await payments.refresh(session, invoice)
                user = await session.get(User, self.alice.id)
                self.assertEqual(user.balance, 0)

    async def test_cancelled_ton_invoices_still_count_toward_open_limit(self):
        for _ in range(payments.OPEN_LIMIT):
            invoice, _ = await self.create("ton")
            async with self.sessions.begin() as session:
                saved = await session.get(Payment, invoice.id)
                await payments.cancel(session, saved)
        with self.assertRaises(payments.PaymentError):
            await self.create("ton")

    async def test_platega_pending_or_missing_after_local_expiry_remains_monitored(self):
        async with self.sessions.begin() as session:
            invoice = Payment(user_id=self.alice.id, provider="platega_card", amount=13000,
                              external_id="test", status="pending", raw={},
                              expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
            session.add(invoice)
            await session.flush()
            self.assertIsNone(await payments.apply(session, invoice, None))
            data = {"id": "test", "currency": "RUB", "amount": "130.00", "payload": f"topup:{invoice.id}", "status": "pending"}
            self.assertIsNone(await payments.apply(session, invoice, data))
            self.assertEqual(invoice.status, "pending")
            data["status"] = "paid"
            result = await payments.apply(session, invoice, data)
            self.assertEqual(result.amount, 13000)

    async def test_platega_service_verifies_amount_and_payload(self):
        async with self.sessions.begin() as session:
            invoice = Payment(user_id=self.alice.id, provider="platega", amount=13000, external_id="test",
                              status="pending", raw={})
            session.add(invoice)
            await session.flush()
            data = {"id": "test", "currency": "RUB", "amount": "130.00", "payload": f"topup:{invoice.id}", "status": "paid"}
            for key, value in [("id", "wrong"), ("amount", "1"), ("currency", "USD"), ("payload", "other")]:
                bad = dict(data, **{key: value})
                from app.integrations.pay import PayError
                with self.assertRaises(PayError):
                    await payments.apply(session, invoice, bad)
            result = await payments.apply(session, invoice, data)
            self.assertEqual(result.amount, 13000)


if __name__ == "__main__":
    unittest.main()
