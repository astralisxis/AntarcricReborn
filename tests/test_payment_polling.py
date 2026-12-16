"""Polling must reach newer invoices and release SQLite before network waits."""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.db import Base
    from app.models import BalanceTx, Payment, Setting, User
    from app.services import payments


class PaymentPollingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="antarctic-polling-")
        path = Path(self.directory.name, "polling.db").as_posix()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 0.1})
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions.begin() as session:
            self.user = User(tg_id=30101)
            session.add(self.user)
        self.notifications = []

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def add_invoices(self, providers):
        async with self.sessions.begin() as session:
            rows = [Payment(user_id=self.user.id, provider=provider, external_id=f"invoice-{index}",
                            amount=13000, raw={}, status="pending",
                            expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
                    for index, provider in enumerate(providers)]
            session.add_all(rows)
        return rows

    def paid_platega(self, payment):
        return {"id": payment.external_id, "currency": "RUB", "amount": "130.00",
                "payload": f"topup:{payment.id}", "status": "paid"}

    async def run_loop(self, *, ticks=1, notify=None):
        remaining = ticks

        async def tick(_interval):
            nonlocal remaining
            remaining -= 1
            if remaining == 0:
                raise asyncio.CancelledError

        if notify is None:
            async def notify(item):
                self.notifications.append(item)

        with patch.object(payments, "session_scope", self.sessions.begin), \
             patch.object(payments.asyncio, "sleep", side_effect=tick):
            with self.assertRaises(asyncio.CancelledError):
                await payments.poll_loop(notify=notify, interval=0)

    async def write_probe(self, key, expected_balance):
        # A second connection must acquire SQLite's writer immediately, and
        # the preceding credit must already be visible there.
        async with self.sessions.begin() as session:
            session.add(Setting(key=key, value="probe"))
            await session.flush()
            self.assertEqual((await session.get(User, self.user.id)).balance, expected_balance)

    async def test_200_stale_platega_invoices_do_not_starve_new_payment(self):
        rows = await self.add_invoices(["platega"] * 200 + ["platega_card"])
        calls = []

        async def fetch(external_id):
            calls.append(external_id)
            return self.paid_platega(rows[-1]) if external_id == rows[-1].external_id else None

        client = SimpleNamespace(get_invoice=AsyncMock(side_effect=fetch))
        with patch("app.integrations.platega.get_platega", return_value=client):
            await self.run_loop(ticks=2)

        self.assertEqual(calls[200], rows[-1].external_id)
        self.assertEqual([item.payment_id for item in self.notifications], [rows[-1].id])
        async with self.sessions.begin() as session:
            self.assertEqual((await session.get(User, self.user.id)).balance, 13000)
            self.assertEqual(await session.scalar(select(func.count()).select_from(Payment)
                                                 .where(Payment.status == "pending")), 200)
            self.assertEqual(await session.scalar(select(func.count()).select_from(BalanceTx)), 1)

    async def test_each_credit_commits_before_next_provider_and_notification(self):
        rows = await self.add_invoices(["cryptobot", "xrocket", "platega"])
        calls = []

        async def crypto_fetch(**_kwargs):
            await self.write_probe("provider-crypto", 0)
            calls.append("crypto")
            return [{"invoice_id": rows[0].external_id, "status": "paid"}]

        async def rocket_fetch(_external_id):
            await self.write_probe("provider-rocket", 13000)
            calls.append("rocket")
            return {"status": "paid"}

        async def platega_fetch(_external_id):
            await self.write_probe("provider-platega", 26000)
            calls.append("platega")
            return self.paid_platega(rows[2])

        async def notify(item):
            await self.write_probe(f"notification-{item.payment_id}", item.balance)
            self.notifications.append(item)

        crypto = SimpleNamespace(ready=True, get_invoices=AsyncMock(side_effect=crypto_fetch))
        rocket = SimpleNamespace(ready=True, get_invoice=AsyncMock(side_effect=rocket_fetch))
        platega = SimpleNamespace(get_invoice=AsyncMock(side_effect=platega_fetch))
        with patch.object(payments.cb, "get_cryptobot", return_value=crypto), \
             patch.object(payments.xr, "get_xrocket", return_value=rocket), \
             patch("app.integrations.platega.get_platega", return_value=platega):
            await self.run_loop(notify=notify)
        self.assertEqual(calls, ["crypto", "rocket", "platega"])
        self.assertEqual([item.payment_id for item in self.notifications], [row.id for row in rows])

    async def test_poll_pending_fetches_all_responses_before_its_first_write(self):
        rows = await self.add_invoices(["cryptobot", "platega"])

        async def fetch(_external_id):
            await self.write_probe("caller-managed-provider", 0)
            return self.paid_platega(rows[1])

        crypto = SimpleNamespace(ready=True, get_invoices=AsyncMock(return_value=[
            {"invoice_id": rows[0].external_id, "status": "paid"}]))
        platega = SimpleNamespace(get_invoice=AsyncMock(side_effect=fetch))
        with patch.object(payments.cb, "get_cryptobot", return_value=crypto), \
             patch("app.integrations.platega.get_platega", return_value=platega):
            async with self.sessions.begin() as session:
                results = await payments.poll_pending(session)
            self.assertEqual([item.payment_id for item in results], [row.id for row in rows])
            async with self.sessions.begin() as session:
                self.assertEqual(await payments.poll_pending(session), [])

    async def test_rotating_page_wraps_without_duplicates_and_keeps_ton_grace(self):
        rows = await self.add_invoices(["platega"] * 3 + ["ton"] * 2)
        async with self.sessions.begin() as session:
            for index in (3, 4):
                row = await session.get(Payment, rows[index].id)
                row.status = "expired"
                row.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5 if index == 3 else 20)
        async with self.sessions.begin() as session:
            first = await payments.pending(session, limit=3)
            second = await payments.pending(session, limit=3, after_id=first[-1].id)
        self.assertEqual([p.id for p in first], [p.id for p in rows[:3]])
        self.assertEqual([p.id for p in second], [rows[3].id, rows[0].id, rows[1].id])

    async def test_bad_platega_response_does_not_cancel_valid_batch_credit(self):
        rows = await self.add_invoices(["platega", "platega_card"])
        responses = {row.external_id: self.paid_platega(row) for row in rows}
        responses[rows[0].external_id]["amount"] = "1.00"
        client = SimpleNamespace(get_invoice=AsyncMock(side_effect=lambda key: responses[key]))
        with patch("app.integrations.platega.get_platega", return_value=client), \
             self.assertLogs("payments", level="WARNING"):
            async with self.sessions.begin() as session:
                results = await payments.poll_pending(session)
        self.assertEqual([item.payment_id for item in results], [rows[1].id])
        async with self.sessions.begin() as session:
            self.assertEqual((await session.get(Payment, rows[0].id)).status, "pending")
            self.assertEqual((await session.get(User, self.user.id)).balance, 13000)


if __name__ == "__main__":
    unittest.main()
