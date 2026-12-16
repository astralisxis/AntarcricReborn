"""The dedicated Stars worker consumes native payments without duplicate polling."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.bot import main as main_bot, stars_main
    from app.bot.handlers import topup
    from app.bot.payment_support import payment_support
    from app.config import settings
    import run as launcher


class StarsDispatcherTests(unittest.TestCase):
    def test_independent_dispatchers_register_both_native_payment_events(self):
        first = stars_main.build_dispatcher()
        second = stars_main.build_dispatcher()
        self.assertIsNot(first.sub_routers[0], second.sub_routers[0])
        router = first.sub_routers[0]
        self.assertIs(router.pre_checkout_query.handlers[0].callback, topup.stars_checkout)
        self.assertIs(router.message.handlers[0].callback, topup.stars_paid)
        self.assertIn("pre_checkout_query", first.resolve_used_update_types())
        self.assertIn("message", first.resolve_used_update_types())

    def test_launcher_starts_only_distinct_enabled_stars_token(self):
        for main, stars, enabled, expected in (
            ("", "", "true", False),
            ("main", "main", "true", False),
            ("main", "stars", "true", True),
            ("", "stars", "true", True),
            ("main", "stars", "false", False),
        ):
            with self.subTest(main=main, stars=stars, enabled=enabled):
                with patch.dict(os.environ, {
                    "BOT_TOKEN": main, "STARS_BOT_TOKEN": stars, "RUN_STARS_BOT": enabled,
                    "SUPPORT_BOT_TOKEN": "", "CLOUDFLARED_TUNNEL_TOKEN": "",
                }):
                    services = launcher.hosted_services("python", allow_tunnel=False)
                    workers = [s for s in services if s.command[-1] == "app.bot.stars_main"]
                    self.assertEqual(bool(workers), expected)

    def test_both_bots_register_payment_support_and_advertise_command(self):
        # The shared production routers belong to one main dispatcher. Isolate
        # them so this registration check cannot reparent the global routers.
        with patch.object(main_bot, "ROUTERS", ()):
            main = main_bot.build_dispatcher()
        stars = stars_main.build_dispatcher()
        self.assertIn(payment_support, [handler.callback for handler in main.message.handlers])
        self.assertIn(payment_support, [handler.callback for handler in stars.sub_routers[0].message.handlers])
        self.assertIn("paysupport", {command.command for command in main_bot.COMMANDS})
        self.assertIn("paysupport", {command.command for command in stars_main.COMMANDS})


class StarsIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_mismatched_bot_identity_is_rejected_before_polling(self):
        bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="another_bot", id=1)))
        with patch.object(settings, "stars_bot_username", "AntarStart_bot", create=True):
            with self.assertRaisesRegex(RuntimeError, "другому боту"):
                await stars_main.check_identity(bot)

    async def test_expected_bot_identity_is_case_insensitive(self):
        bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="AntarStart_bot", id=1)))
        with patch.object(settings, "stars_bot_username", "@antarstart_BOT", create=True):
            await stars_main.check_identity(bot)
        bot.get_me.assert_awaited_once()

    async def test_same_token_leaves_polling_to_main_bot(self):
        with patch.object(settings, "stars_bot_token", "same-token", create=True), \
             patch.object(settings, "bot_token", "same-token"), \
             patch.object(stars_main, "setup_logging"), \
             patch.object(stars_main, "build_bot") as build:
            await stars_main.run()
        build.assert_not_called()

    async def test_main_bot_enforces_stars_identity_when_sharing_token(self):
        bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="wrong_bot", id=1)))
        with patch.object(settings, "stars_bot_token", "same-token"), \
             patch.object(settings, "bot_token", "same-token"), \
             patch.object(settings, "stars_bot_username", "AntarStart_bot"):
            with self.assertRaisesRegex(RuntimeError, "другому боту"):
                await main_bot.check_identity(bot)


if __name__ == "__main__":
    unittest.main()
