import unittest

from app.money import fmt_money, parse_rub


class MoneyTests(unittest.TestCase):
    def test_formatted_values_round_trip(self):
        for kop in (0, 1, -1, 125050, -1234567, 2**63 - 1, -(2**63)):
            with self.subTest(kop=kop):
                self.assertEqual(parse_rub(fmt_money(kop, sign=True)), kop)

    def test_ruble_input_and_rounding(self):
        self.assertEqual(parse_rub("1 200,505 ₽"), 120051)
        self.assertEqual(parse_rub("₽ 49"), 4900)
        self.assertEqual(parse_rub(-1.005), -101)

    def test_invalid_or_unrepresentable_values(self):
        for amount in (
            None,
            "",
            "2₽5",
            "2_5",
            "NaN",
            float("inf"),
            float("nan"),
            "92233720368547758.08",
            "-92233720368547758.09",
            10**30,
        ):
            with self.subTest(amount=amount):
                self.assertIsNone(parse_rub(amount))
