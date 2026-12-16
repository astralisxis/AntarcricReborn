"""Bot payment links must authenticate once without losing the requested amount."""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.db import Base
    from app.models import Payment, TopupLoginToken, User
    from app.services import topup_login


class TopupLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="antarctic-topup-link-")
        database = Path(self.directory.name) / "links.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{database.as_posix()}", connect_args={"timeout": 10}
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions.begin() as session:
            self.alice = User(tg_id=201001, username="alice")
            self.bob = User(tg_id=201002, username="bob")
            session.add_all([self.alice, self.bob])

        from app.web import main as web
        self.web = web
        self.previous_dependency = web.app.dependency_overrides.get(web.db.get_session)

        async def test_session():
            async with self.sessions() as session:
                yield session

        web.app.dependency_overrides[web.db.get_session] = test_session

    async def asyncTearDown(self):
        if self.previous_dependency is None:
            self.web.app.dependency_overrides.pop(self.web.db.get_session, None)
        else:
            self.web.app.dependency_overrides[self.web.db.get_session] = self.previous_dependency
        await self.engine.dispose()
        self.directory.cleanup()

    async def link(self, user=None, amount=12345):
        async with self.sessions.begin() as session:
            return await topup_login.create(session, user or self.alice, amount)

    @staticmethod
    def token(link):
        return parse_qs(urlparse(link).query)["token"][0]

    async def redeem(self, token):
        async with self.sessions.begin() as session:
            return await topup_login.consume(session, token)

    def client(self):
        import httpx
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.web.app), base_url="https://testserver"
        )

    async def test_token_is_hashed_and_bound_to_exact_account_and_amount(self):
        link = await self.link()
        token = self.token(link)
        async with self.sessions() as session:
            stored = await session.scalar(select(TopupLoginToken))
            self.assertEqual(stored.token_hash, hashlib.sha256(token.encode()).hexdigest())
            self.assertNotIn(token, stored.token_hash)
            self.assertEqual(stored.expires_at - stored.created_at, 600)
        user, amount = await self.redeem(token)
        self.assertEqual((user.id, amount), (self.alice.id, 12345))
        with self.assertRaises(topup_login.LoginError):
            await self.redeem(token)

    async def test_concurrent_redemptions_only_authorize_one_request(self):
        token = self.token(await self.link())
        outcomes = await asyncio.gather(self.redeem(token), self.redeem(token), return_exceptions=True)
        self.assertEqual(sum(isinstance(item, tuple) for item in outcomes), 1)
        self.assertEqual(sum(isinstance(item, topup_login.LoginError) for item in outcomes), 1)

    async def test_expired_malformed_and_unknown_tokens_are_rejected(self):
        token = self.token(await self.link())
        async with self.sessions.begin() as session:
            await session.execute(update(TopupLoginToken).values(expires_at=int(time.time()) - 1))
        for value in (token, "", "../../users/1", "A" * 43):
            with self.subTest(value=value), self.assertRaises(topup_login.LoginError):
                await self.redeem(value)

    async def test_account_restrictions_are_rechecked_after_link_creation(self):
        for flag in ("is_banned", "restrict_topup"):
            link = await self.link()
            async with self.sessions.begin() as session:
                await session.execute(update(User).where(User.id == self.alice.id).values(**{flag: True}))
            with self.subTest(flag=flag), self.assertRaises(topup_login.LoginError):
                await self.redeem(self.token(link))
            async with self.sessions.begin() as session:
                await session.execute(update(User).where(User.id == self.alice.id).values(**{flag: False}))

    async def test_creation_rejects_bad_amounts_and_non_telegram_accounts(self):
        for amount in (0, 1, True, 123.45, 10000001):
            with self.subTest(amount=amount), self.assertRaises(topup_login.LoginError):
                await self.link(amount=amount)
        async with self.sessions.begin() as session:
            google_user = User(tg_id=-201003, auth_provider="google")
            session.add(google_user)
            await session.flush()
            with self.assertRaises(topup_login.LoginError):
                await topup_login.create(session, google_user, 5000)

    async def test_http_login_replaces_existing_account_and_presets_amount(self):
        async with self.client() as browser:
            bob_link = await self.link(self.bob, 5000)
            response = await browser.get(f"/auth/topup?token={self.token(bob_link)}")
            self.assertEqual(response.status_code, 303)
            self.assertEqual((await browser.get("/api/me")).json()["id"], self.bob.id)

            alice_link = await self.link(amount=12345)
            response = await browser.get(f"/auth/topup?token={self.token(alice_link)}")
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/topup")
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            self.assertEqual((await browser.get("/api/me")).json()["id"], self.alice.id)
            with patch.object(self.web.payments, "methods", AsyncMock(return_value=[])) as methods:
                response = await browser.get("/api/topup")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["suggested_amount"], 12345)
            self.assertEqual(methods.await_args.kwargs, {"channel": "web"})

            # Following a used link in another browser cannot reuse the login.
            async with self.client() as stranger:
                response = await stranger.get(f"/auth/topup?token={self.token(alice_link)}")
                self.assertEqual(response.headers["location"], "/login?error=topup_link_invalid")
                self.assertFalse((await stranger.get("/api/me")).json()["authenticated"])
                response = await stranger.get(response.headers["location"])
                self.assertIn("Получите новую ссылку", response.text)

    async def test_website_rejects_bot_only_payment_methods_before_creating_invoice(self):
        async with self.client() as browser:
            link = await self.link()
            await browser.get(f"/auth/topup?token={self.token(link)}")
            with patch.object(self.web.payments, "create", AsyncMock()) as create:
                for provider in ("stars", "ton"):
                    response = await browser.post("/api/topup/invoices", json={"provider": provider, "amount": 12345})
                    self.assertEqual(response.status_code, 400)
                create.assert_not_awaited()

    async def test_website_hides_bot_invoices_and_creates_with_web_channel(self):
        async with self.client() as browser:
            link = await self.link()
            await browser.get(f"/auth/topup?token={self.token(link)}")
            invoices = [SimpleNamespace(id=n, provider=provider, amount=12345, invoice_url="https://pay.example", status="pending")
                        for n, provider in enumerate(("stars", "ton", "cryptobot"), 1)]
            with patch.object(self.web.payments, "methods", AsyncMock(return_value=[])), patch.object(self.web.payments, "open_invoices", AsyncMock(return_value=invoices)):
                response = await browser.get("/api/topup")
            self.assertEqual([invoice["provider"] for invoice in response.json()["invoices"]], ["cryptobot"])
            invoice = SimpleNamespace(id=10, provider="cryptobot", amount=12345, invoice_url="https://pay.example")
            quote = SimpleNamespace(charge_text="123.45 RUB")
            with patch.object(self.web.payments, "create", AsyncMock(return_value=(invoice, quote))) as create:
                response = await browser.post("/api/topup/invoices", json={"provider": "cryptobot", "amount": 12345})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(create.await_args.kwargs, {"channel": "web"})

    async def test_invoice_actions_reject_cross_site_and_other_users_payments(self):
        async with self.sessions.begin() as session:
            invoice = Payment(user_id=self.bob.id, provider="platega", amount=12345,
                              status="pending", asset="RUB")
            session.add(invoice)
            await session.flush()
            invoice_id = invoice.id
        async with self.client() as browser:
            link = await self.link()
            await browser.get(f"/auth/topup?token={self.token(link)}")
            with patch.object(self.web.payments, "refresh", AsyncMock()) as refresh, patch.object(self.web.payments, "cancel", AsyncMock()) as cancel:
                for action in ("check", "cancel"):
                    response = await browser.post(f"/api/topup/invoices/{invoice_id}/{action}", headers={"Origin": "https://other.example"})
                    self.assertEqual(response.status_code, 403)
                    response = await browser.post(f"/api/topup/invoices/{invoice_id}/{action}")
                    self.assertEqual(response.status_code, 404)
                refresh.assert_not_awaited()
                cancel.assert_not_awaited()

    async def test_invoice_check_and_cancellation_persist_before_http_response(self):
        async with self.sessions.begin() as session:
            paid = Payment(user_id=self.alice.id, provider="platega", amount=12345,
                           status="pending", asset="RUB")
            cancelled = Payment(user_id=self.alice.id, provider="stars", amount=5000,
                                status="pending", asset="XTR")
            session.add_all([paid, cancelled])
            await session.flush()
            paid_id, cancelled_id = paid.id, cancelled.id

        async def verified_paid(session, payment):
            return await self.web.payments.mark_paid(session, payment)

        async with self.client() as browser:
            link = await self.link()
            await browser.get(f"/auth/topup?token={self.token(link)}")
            with patch.object(self.web.payments, "refresh", AsyncMock(side_effect=verified_paid)):
                response = await browser.post(f"/api/topup/invoices/{paid_id}/check")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "paid")
            response = await browser.post(f"/api/topup/invoices/{cancelled_id}/cancel")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "expired")

        async with self.sessions() as session:
            user = await session.get(User, self.alice.id)
            self.assertEqual(user.balance, 12345)
            self.assertEqual((await session.get(Payment, paid_id)).status, "paid")
            self.assertEqual((await session.get(Payment, cancelled_id)).status, "expired")


if __name__ == "__main__":
    unittest.main()
