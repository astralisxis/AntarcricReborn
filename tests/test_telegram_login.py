"""One-time bot login must bind one Telegram account to one browser session.

All persistence in these tests lives in a temporary SQLite database. No bot or
provider requests are made, and the configured application database is unused.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(
    os.environ,
    {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"},
):
    from app.db import Base
    from app.models import TelegramLoginChallenge, User
    from app.services import telegram_login


class TelegramLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="antarctic-login-test-")
        database = Path(self.directory.name) / "login.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{database.as_posix()}",
            connect_args={"timeout": 10},
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions.begin() as session:
            self.alice = User(tg_id=100001, username="alice")
            self.bob = User(tg_id=100002, username="bob")
            session.add_all([self.alice, self.bob])
        from app.web import main as web

        self.web = web
        self._previous_dependency = web.app.dependency_overrides.get(web.db.get_session)

        async def get_test_session():
            async with self.sessions() as session:
                yield session

        web.app.dependency_overrides[web.db.get_session] = get_test_session
        self.browser_secret = "browser-secret-known-only-to-original-session"

    async def asyncTearDown(self):
        if self._previous_dependency is None:
            self.web.app.dependency_overrides.pop(self.web.db.get_session, None)
        else:
            self.web.app.dependency_overrides[self.web.db.get_session] = self._previous_dependency
        await self.engine.dispose()
        self.directory.cleanup()

    async def http_client(self):
        import httpx

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.web.app),
            base_url="https://testserver",
        )

    def fake_bot_settings(self):
        return (
            patch.object(self.web.settings, "bot_token", "123456:TEST-ONLY-TOKEN"),
            patch.object(self.web.settings, "bot_username", "test_shop_bot"),
        )

    async def create_challenge(self, browser_secret=None):
        async with self.sessions.begin() as session:
            return await telegram_login.create(
                session,
                browser_secret=browser_secret or self.browser_secret,
                site_host="shop.example",
            )

    async def claim_challenge(self, code, user=None):
        async with self.sessions.begin() as session:
            return await telegram_login.claim(session, code, user or self.alice)

    async def approve_challenge(self, challenge_id, user=None):
        async with self.sessions.begin() as session:
            await telegram_login.decide(
                session, challenge_id, user or self.alice, approve=True
            )

    async def consume_challenge(self, challenge_id, browser_secret=None):
        async with self.sessions.begin() as session:
            return await telegram_login.consume(
                session, challenge_id, browser_secret or self.browser_secret
            )

    async def challenge_status(self, challenge_id, browser_secret=None):
        async with self.sessions() as session:
            return await telegram_login.status(
                session, challenge_id, browser_secret or self.browser_secret
            )

    async def approved_challenge(self):
        challenge, code = await self.create_challenge()
        await self.claim_challenge(code)
        await self.approve_challenge(challenge.id)
        return challenge, code

    async def test_start_and_claim_do_not_authorize_without_confirmation(self):
        challenge, code = await self.create_challenge()
        self.assertEqual(await self.challenge_status(challenge.id), "pending")
        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(challenge.id)

        claimed = await self.claim_challenge(code)
        self.assertEqual(claimed.user_id, self.alice.id)
        self.assertEqual(await self.challenge_status(challenge.id), "claimed")
        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(challenge.id)

    async def test_confirmation_and_consumption_succeed_only_once(self):
        challenge, code = await self.approved_challenge()
        self.assertEqual(await self.challenge_status(challenge.id), "approved")
        user = await self.consume_challenge(challenge.id)
        self.assertEqual(user.id, self.alice.id)
        self.assertEqual(user.tg_id, self.alice.tg_id)

        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(challenge.id)
        with self.assertRaises(telegram_login.LoginError):
            await self.claim_challenge(code)
        with self.assertRaises(telegram_login.LoginError):
            await self.approve_challenge(challenge.id)

    async def test_another_browser_cannot_complete_or_observe_approval(self):
        challenge, _ = await self.approved_challenge()
        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(challenge.id, "another-browser-secret")
        try:
            leaked_status = await self.challenge_status(
                challenge.id, "another-browser-secret"
            )
        except telegram_login.LoginError:
            pass
        else:
            self.assertNotEqual(leaked_status, "approved")
        self.assertEqual(await self.challenge_status(challenge.id), "approved")
        self.assertEqual((await self.consume_challenge(challenge.id)).id, self.alice.id)

    async def test_another_telegram_user_cannot_claim_or_decide(self):
        challenge, code = await self.create_challenge()
        await self.claim_challenge(code)
        with self.assertRaises(telegram_login.LoginError):
            await self.claim_challenge(code, self.bob)
        async with self.sessions() as session:
            for approve in (True, False):
                with self.subTest(approve=approve):
                    with self.assertRaises(telegram_login.LoginError):
                        await telegram_login.decide(
                            session, challenge.id, self.bob, approve=approve
                        )
                    await session.rollback()
        self.assertEqual(await self.challenge_status(challenge.id), "claimed")
        await self.approve_challenge(challenge.id)
        self.assertEqual((await self.consume_challenge(challenge.id)).id, self.alice.id)

    async def test_pending_challenge_cannot_be_approved_by_guessing_its_id(self):
        challenge, _ = await self.create_challenge()
        with self.assertRaises(telegram_login.LoginError):
            await self.approve_challenge(challenge.id)
        self.assertEqual(await self.challenge_status(challenge.id), "pending")

    async def test_denied_challenge_cannot_be_reopened_or_consumed(self):
        challenge, code = await self.create_challenge()
        await self.claim_challenge(code)
        async with self.sessions.begin() as session:
            await telegram_login.decide(session, challenge.id, self.alice, approve=False)
        self.assertEqual(await self.challenge_status(challenge.id), "denied")
        with self.assertRaises(telegram_login.LoginError):
            await self.claim_challenge(code)
        with self.assertRaises(telegram_login.LoginError):
            await self.approve_challenge(challenge.id)
        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(challenge.id)

    async def test_code_expires_at_the_exact_deadline_before_claim(self):
        now = 1_800_000_000
        with patch("time.time", return_value=now):
            challenge, code = await self.create_challenge()
        self.assertEqual(challenge.expires_at, now + telegram_login.TTL_SECONDS)
        with patch("time.time", return_value=challenge.expires_at):
            self.assertEqual(await self.challenge_status(challenge.id), "expired")
            with self.assertRaises(telegram_login.LoginError):
                await self.claim_challenge(code)

    async def test_approval_does_not_extend_the_original_expiry(self):
        now = 1_800_000_000
        with patch("time.time", return_value=now):
            challenge, _ = await self.approved_challenge()
        with patch("time.time", return_value=challenge.expires_at):
            self.assertEqual(await self.challenge_status(challenge.id), "expired")
            with self.assertRaises(telegram_login.LoginError):
                await self.consume_challenge(challenge.id)

    async def test_new_code_invalidates_the_previous_approved_code(self):
        previous, previous_code = await self.approved_challenge()
        current, code = await self.create_challenge()
        self.assertNotEqual(previous_code, code)
        with self.assertRaises(telegram_login.LoginError):
            await self.consume_challenge(previous.id)
        with self.assertRaises(telegram_login.LoginError):
            await self.claim_challenge(previous_code)
        self.assertEqual(await self.challenge_status(current.id), "pending")
        await self.claim_challenge(code)
        await self.approve_challenge(current.id)
        self.assertEqual((await self.consume_challenge(current.id)).id, self.alice.id)

    async def test_new_code_invalidates_previous_codes_even_from_stale_tabs(self):
        first, first_code = await self.create_challenge()
        second, second_code = await self.create_challenge()
        self.assertNotEqual(first_code, second_code)
        self.assertEqual(await self.challenge_status(first.id), "denied")
        with self.assertRaises(telegram_login.LoginError):
            await self.claim_challenge(first_code)
        self.assertEqual(await self.challenge_status(second.id), "pending")
        await self.claim_challenge(second_code)
        await self.approve_challenge(second.id)
        self.assertEqual((await self.consume_challenge(second.id)).id, self.alice.id)

    async def test_unknown_or_malformed_code_does_not_claim_a_session(self):
        challenge, _ = await self.create_challenge()
        for code in ("", "not-a-login-code", "0" * 24, "x" * 1000):
            with self.subTest(code_length=len(code)):
                with self.assertRaises(telegram_login.LoginError):
                    await self.claim_challenge(code)
        self.assertEqual(await self.challenge_status(challenge.id), "pending")

    async def test_secrets_are_not_stored_in_plaintext_or_put_in_the_deep_link(self):
        challenge, code = await self.create_challenge()
        # Telegram start payloads allow only A-Z, a-z, 0-9, _ and -, up to 64
        # characters. The separate browser secret must never be that payload.
        self.assertIsNotNone(re.fullmatch(r"[A-Za-z0-9_-]{20,59}", code))
        self.assertNotIn(self.browser_secret, code)
        async with self.sessions() as session:
            persisted = await session.get(TelegramLoginChallenge, challenge.id)
            self.assertNotEqual(persisted.token_hash, code)
            self.assertNotEqual(persisted.browser_hash, self.browser_secret)

    async def test_concurrent_browser_completion_has_one_winner(self):
        challenge, _ = await self.approved_challenge()
        first, second = await asyncio.gather(
            self.consume_challenge(challenge.id),
            self.consume_challenge(challenge.id),
            return_exceptions=True,
        )
        results = (first, second)
        self.assertEqual(sum(isinstance(result, User) for result in results), 1)
        self.assertEqual(
            sum(isinstance(result, telegram_login.LoginError) for result in results), 1
        )

    async def test_concurrent_telegram_claims_cannot_switch_accounts(self):
        challenge, code = await self.create_challenge()
        outcomes = await asyncio.gather(
            self.claim_challenge(code, self.alice),
            self.claim_challenge(code, self.bob),
            return_exceptions=True,
        )
        winners = [result for result in outcomes if isinstance(result, TelegramLoginChallenge)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(
            sum(isinstance(result, telegram_login.LoginError) for result in outcomes), 1
        )
        winner = self.alice if winners[0].user_id == self.alice.id else self.bob
        await self.approve_challenge(challenge.id, winner)
        self.assertEqual((await self.consume_challenge(challenge.id)).id, winner.id)

    async def test_http_start_returns_deep_link_and_binds_cookie_to_original_browser(self):
        token_patch, username_patch = self.fake_bot_settings()
        with token_patch, username_patch:
            async with await self.http_client() as browser:
                response = await browser.post(
                    "/auth/telegram/start", headers={"Origin": "https://testserver"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                self.assertRegex(data["code"], r"^[A-F0-9]{24}$")
                self.assertEqual(
                    data["bot_url"],
                    f"https://t.me/test_shop_bot?start=auth_{data['code']}",
                )
                self.assertEqual(data["expires_in"], telegram_login.TTL_SECONDS)
                pending = await browser.get("/auth/telegram/status")
                self.assertEqual(pending.json(), {"status": "pending"})
                # A delayed polling reply must not overwrite the newer signed
                # login cookie after finish has completed in another request.
                self.assertNotIn("set-cookie", pending.headers)
                self.assertEqual(
                    (await browser.post(
                        "/auth/telegram/finish", headers={"Origin": "https://testserver"}
                    )).status_code,
                    401,
                )
                async with await self.http_client() as other_browser:
                    self.assertEqual(
                        (await other_browser.get("/auth/telegram/status")).status_code,
                        401,
                    )

    async def test_http_flow_requires_confirm_then_sets_only_the_original_browser_session(self):
        token_patch, username_patch = self.fake_bot_settings()
        with token_patch, username_patch:
            async with await self.http_client() as browser:
                started = await browser.post(
                    "/auth/telegram/start", headers={"Origin": "https://testserver"}
                )
                self.assertEqual(started.status_code, 200, started.text)
                code = started.json()["code"]

                challenge = await self.claim_challenge(code)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).json(),
                    {"status": "claimed"},
                )
                finish = await browser.post(
                    "/auth/telegram/finish", headers={"Origin": "https://testserver"}
                )
                self.assertEqual(finish.status_code, 401)
                self.assertFalse((await browser.get("/api/me")).json()["authenticated"])

                await self.approve_challenge(challenge.id)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).json(),
                    {"status": "approved"},
                )
                stale_cookie = browser.cookies.get("web_session")
                finish = await browser.post(
                    "/auth/telegram/finish", headers={"Origin": "https://testserver"}
                )
                self.assertEqual(finish.status_code, 200, finish.text)
                self.assertEqual(finish.json(), {"ok": True, "redirect": "/shop"})
                profile = await browser.get("/api/me")
                self.assertTrue(profile.json()["authenticated"])
                self.assertEqual(profile.json()["id"], self.alice.id)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).status_code,
                    401,
                )
                self.assertEqual(
                    (await browser.post(
                        "/auth/telegram/finish", headers={"Origin": "https://testserver"}
                    )).status_code,
                    401,
                )
                async with await self.http_client() as other_browser:
                    self.assertFalse((await other_browser.get("/api/me")).json()["authenticated"])
                    other_browser.headers["Cookie"] = f"web_session={stale_cookie}"
                    self.assertEqual(
                        (await other_browser.get("/auth/telegram/status")).json(),
                        {"status": "expired"},
                    )
                    self.assertEqual(
                        (await other_browser.post("/auth/telegram/finish")).status_code,
                        401,
                    )
                    self.assertFalse((await other_browser.get("/api/me")).json()["authenticated"])

    async def test_http_auth_endpoints_reject_cross_site_requests(self):
        token_patch, username_patch = self.fake_bot_settings()
        with token_patch, username_patch:
            async with await self.http_client() as browser:
                response = await browser.post(
                    "/auth/telegram/start", headers={"Sec-Fetch-Site": "cross-site"}
                )
                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).status_code, 401
                )
                response = await browser.post(
                    "/auth/telegram/start", headers={"Origin": "https://other.example"}
                )
                self.assertEqual(response.status_code, 403)
                response = await browser.post("/auth/telegram/start")
                self.assertEqual(response.status_code, 200, response.text)
                challenge = await self.claim_challenge(response.json()["code"])
                await self.approve_challenge(challenge.id)
                for headers in (
                    {"Sec-Fetch-Site": "cross-site"},
                    {"Origin": "https://other.example"},
                ):
                    with self.subTest(headers=headers):
                        response = await browser.post("/auth/telegram/finish", headers=headers)
                        self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).json(),
                    {"status": "approved"},
                )

    async def test_http_cancel_invalidates_an_approved_code_and_clears_browser_cookie(self):
        token_patch, username_patch = self.fake_bot_settings()
        with token_patch, username_patch:
            async with await self.http_client() as browser:
                started = await browser.post("/auth/telegram/start")
                self.assertEqual(started.status_code, 200, started.text)
                code = started.json()["code"]
                challenge = await self.claim_challenge(code)
                await self.approve_challenge(challenge.id)
                stale_cookie = browser.cookies.get("web_session")
                cancelled = await browser.post(
                    "/auth/telegram/cancel", headers={"Origin": "https://testserver"}
                )
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).status_code, 401
                )
                self.assertEqual(
                    (await browser.post("/auth/telegram/finish")).status_code, 401
                )
                with self.assertRaises(telegram_login.LoginError):
                    await self.claim_challenge(code)
                browser.headers["Cookie"] = f"web_session={stale_cookie}"
                self.assertEqual(
                    (await browser.get("/auth/telegram/status")).json(),
                    {"status": "denied"},
                )
                self.assertEqual(
                    (await browser.post("/auth/telegram/finish")).status_code, 401
                )

    async def test_bot_middleware_does_not_store_login_codes_in_profiles_or_events(self):
        from aiogram.types import Message

        from app.bot.middlewares import UserMiddleware
        from app.bot import middlewares

        secret_payload = "auth_" + "A1B2" * 6
        for tg_id, payload in ((200001, secret_payload), (200002, "gift_example")):
            with self.subTest(payload_kind=payload.split("_", 1)[0]):
                message = Message.model_validate({
                    "message_id": tg_id,
                    "date": 1_800_000_000,
                    "chat": {"id": tg_id, "type": "private"},
                    "from": {"id": tg_id, "first_name": "Test", "is_bot": False},
                    "text": f"/start {payload}",
                })
                handler = AsyncMock()
                user = SimpleNamespace(id=tg_id, is_banned=False, start_payload=None)
                session = SimpleNamespace(commit=AsyncMock())
                data = {"session": session, "event_from_user": message.from_user}
                with (
                    patch.object(middlewares.users, "touch", new=AsyncMock(return_value=(user, True))) as touch,
                    patch.object(middlewares.users, "unban_if_expired", new=AsyncMock()),
                ):
                    await UserMiddleware()(handler, message, data)
                    handler.assert_awaited_once()
                    session.commit.assert_awaited_once()
                    actual_payload = touch.await_args.kwargs["payload"]
                    if payload == secret_payload:
                        self.assertIsNone(actual_payload)
                    else:
                        self.assertEqual(actual_payload, payload)


if __name__ == "__main__":
    unittest.main()
