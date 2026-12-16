import datetime as dt
import unittest

from app.models import PromoCode
from app.services import promos


class PromoTests(unittest.TestCase):
    def test_expiry_is_exclusive_and_sqlite_times_are_utc(self):
        expiry = dt.datetime(2026, 12, 1, 9)
        promo = PromoCode(is_active=True, expires_at=expiry)
        self.assertTrue(promos.available(promo, now=expiry - dt.timedelta(seconds=1)))
        self.assertFalse(promos.available(promo, now=expiry))
        noon = dt.datetime.fromisoformat("2026-12-01T12:00:00+03:00")
        self.assertEqual(promos.unavailable_reason(promo, now=noon), "срок истёк")

    def test_exhausted_and_disabled_status(self):
        promo = PromoCode(is_active=True, uses_count=1, max_uses=2)
        self.assertTrue(promos.available(promo))
        promo.uses_count += 1
        self.assertEqual(promos.unavailable_reason(promo), "лимит исчерпан")
        self.assertFalse(promos.available(promo))
        promo.is_active = False
        self.assertEqual(promos.unavailable_reason(promo), "выключен")
