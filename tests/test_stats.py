"""Границы календарных периодов и счётчики сводки на SQLite в памяти."""

import datetime as dt
import unittest
from unittest.mock import patch

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import Base
from app.models import User
from app.services import stats


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session = await self.enterAsyncContext(AsyncSession(engine))
        self.now = dt.datetime(2026, 1, 7, 12, tzinfo=dt.timezone(dt.timedelta(hours=3)))
        self.enterContext(patch.object(stats, "now_local", return_value=self.now))

    async def test_seven_local_dates_including_midnight(self):
        # SQLite CURRENT_TIMESTAMP хранит секунды без дробной части.
        self.session.add_all([
            User(tg_id=1, created_at=func.datetime("2025-12-31 20:59:59")),
            User(tg_id=2, created_at=func.datetime("2025-12-31 21:00:00")),
            User(tg_id=3, created_at=func.datetime("2026-01-06 20:59:59")),
            User(tg_id=4, created_at=func.datetime("2026-01-06 21:00:00")),
            User(tg_id=5, created_at=self.now.astimezone(dt.UTC)),
        ])
        data = await stats.collect(self.session)
        self.assertEqual(data.users_today, 2)
        self.assertEqual(data.users_week, 4)
        self.assertEqual(data.users_total, 5)

    async def test_counts_each_currently_restricted_user_once(self):
        now = self.now.astimezone(dt.UTC)
        self.session.add_all([
            User(tg_id=1, is_banned=True, banned_until=now),
            User(tg_id=2, is_banned=True, banned_until=now + dt.timedelta(seconds=1)),
            User(tg_id=3, is_banned=True, restrict_buy=True),
            User(tg_id=4, restrict_support=True),
            User(tg_id=5, restrict_topup=True),
            User(tg_id=6, restrict_buy=True),
            User(tg_id=7),
        ])
        data = await stats.collect(self.session)
        self.assertEqual(data.users_banned, 5)
