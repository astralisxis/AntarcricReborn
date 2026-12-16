import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.handlers import reviews as handlers
from app.db import Base
from app.enums import ReviewStatus
from app.models import Review
from app.services import review_card, reviews


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_buttons_do_not_change_another_review(self):
        state = AsyncMock()
        state.get_data.return_value = {"order_id": 2, "stars": 4}
        state.get_state.return_value = handlers.ReviewStates.text.state
        with patch.object(handlers.common, "answer_callback") as answer:
            for action, handler in [("cancel", handlers.cancel_review), ("skip", handlers.skip_text)]:
                await handler(SimpleNamespace(data=f"rv:{action}:1"), None, None, state)
            self.assertEqual(answer.await_count, 2)
            state.clear.assert_not_awaited()
            current = await handlers._current_review(SimpleNamespace(data="rv:skip:2"), state)
            self.assertEqual(current, (2, 4))

    async def test_immediate_and_background_publish_once(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as first, factory() as second:
            row = Review(stars=4, status=ReviewStatus.PUBLISHED.value)
            first.add(row)
            await first.commit()
            stale = await second.get(Review, row.id)
            bot = AsyncMock()
            bot.send_message.return_value = SimpleNamespace(message_id=123)
            with (
                patch.object(reviews, "channel", return_value="@example"),
                patch.object(reviews, "card_image", return_value=False),
            ):
                await asyncio.gather(
                    reviews.publish_one(first, row, bot),
                    reviews.publish_one(second, stale, bot),
                )
                await reviews.publish_one(second, stale, bot)
            bot.send_message.assert_awaited_once()
            self.assertEqual(stale.channel_message_id, 123)


class CardTests(unittest.TestCase):
    @unittest.skipUnless(review_card.available(), "Pillow отсутствует")
    def test_background_upload_normalizes_dimensions(self):
        blob = io.BytesIO()
        review_card.Image.new("RGB", (300, 300)).save(blob, "PNG")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "background.jpg"
            review_card.save_background(blob.getvalue(), target)
            with review_card.Image.open(target) as image:
                self.assertEqual(image.size, (1280, 520))
                self.assertEqual(image.format, "JPEG")

    def test_ellipsis_fits_last_line(self):
        font = SimpleNamespace(getlength=len)
        lines = review_card._wrap("xxxxx\n" * (review_card.MAX_LINES + 1), font, 5)
        self.assertEqual(lines[-1], "xxxx…")
