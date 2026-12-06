"""Currency minor-unit rules: one exponent map, and boot refusal for the
exponents the 2-dp money columns cannot represent."""

import os
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from common import money
from config.settings import _env_currency


class CurrencyExponentTests(SimpleTestCase):
    def test_two_decimal_currencies_use_exponent_two(self):
        for code in ("INR", "USD", "EUR", "GBP", "usd"):
            with self.subTest(code=code):
                self.assertEqual(money.currency_exponent(code), 2)
                self.assertTrue(money.is_supported_currency(code))

    def test_zero_decimal_currencies_use_exponent_zero(self):
        for code in ("JPY", "KRW", "CLP", "VND", "XOF"):
            with self.subTest(code=code):
                self.assertEqual(money.currency_exponent(code), 0)
                self.assertFalse(money.is_supported_currency(code))

    def test_three_decimal_currencies_use_exponent_three(self):
        for code in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"):
            with self.subTest(code=code):
                self.assertEqual(money.currency_exponent(code), 3)
                self.assertFalse(money.is_supported_currency(code))

    def test_four_decimal_currencies_use_exponent_four(self):
        for code in ("CLF", "UYW"):
            with self.subTest(code=code):
                self.assertEqual(money.currency_exponent(code), 4)
                self.assertFalse(money.is_supported_currency(code))

    def test_codes_without_a_minor_unit_are_unsupported(self):
        for code in ("XAU", "XAG", "XXX"):
            with self.subTest(code=code):
                self.assertIsNone(money.currency_exponent(code))
                self.assertFalse(money.is_supported_currency(code))


class MinorUnitConversionTests(SimpleTestCase):
    def test_two_decimal_amount_scales_by_one_hundred(self):
        self.assertEqual(money.to_minor_units(Decimal("10.00"), "USD"), 1000)
        self.assertEqual(money.from_minor_units(1000, "USD"), Decimal("10.00"))

    def test_zero_decimal_amount_scales_by_one(self):
        self.assertEqual(money.to_minor_units(Decimal("1000.00"), "JPY"), 1000)
        self.assertEqual(money.from_minor_units(1000, "JPY"), Decimal("1000.00"))

    def test_three_decimal_amount_scales_by_one_thousand(self):
        self.assertEqual(money.to_minor_units(Decimal("1.000"), "KWD"), 1000)
        # The schema is 2-dp, so a provider amount is stored at that precision.
        self.assertEqual(money.from_minor_units(1000, "KWD"), Decimal("1.00"))

    def test_four_decimal_amount_scales_by_ten_thousand(self):
        self.assertEqual(money.to_minor_units(Decimal("1.2345"), "CLF"), 12345)

    def test_exact_minor_unit_amounts_are_recognised(self):
        self.assertTrue(money.is_exact_minor_units(Decimal("1000.00"), "JPY"))
        self.assertFalse(money.is_exact_minor_units(Decimal("0.60"), "JPY"))
        self.assertTrue(money.is_exact_minor_units(Decimal("1.02"), "KWD"))
        self.assertTrue(money.is_exact_minor_units(Decimal("10.00"), "USD"))
        self.assertFalse(money.is_exact_minor_units(Decimal("1.00"), "XAU"))

    def test_a_currency_without_a_minor_unit_cannot_be_scaled(self):
        with self.assertRaises(money.UnsupportedCurrencyError):
            money.to_minor_units(Decimal("1.00"), "XAU")
        with self.assertRaises(money.UnsupportedCurrencyError):
            money.from_minor_units(100, "XAU")


class CurrencySettingTests(SimpleTestCase):
    def test_zero_decimal_currency_is_refused(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "JPY"}):
            with self.assertRaises(ImproperlyConfigured) as caught:
                _env_currency("DEFAULT_CURRENCY", "INR")
        self.assertIn("JPY", str(caught.exception))
        self.assertIn("minor", str(caught.exception))

    def test_three_decimal_currency_is_refused(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "KWD"}):
            with self.assertRaises(ImproperlyConfigured) as caught:
                _env_currency("DEFAULT_CURRENCY", "INR")
        self.assertIn("KWD", str(caught.exception))
        self.assertIn("minor", str(caught.exception))

    def test_currency_without_a_minor_unit_is_refused(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "XAU"}):
            with self.assertRaises(ImproperlyConfigured) as caught:
                _env_currency("DEFAULT_CURRENCY", "INR")
        self.assertIn("XAU", str(caught.exception))
        self.assertIn("no minor unit", str(caught.exception))

    def test_two_decimal_currency_is_still_accepted(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "usd"}):
            self.assertEqual(_env_currency("DEFAULT_CURRENCY", "INR"), "USD")

    def test_malformed_currency_still_falls_back(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "rupees"}):
            with self.assertLogs("config.settings", level="WARNING"):
                self.assertEqual(_env_currency("DEFAULT_CURRENCY", "INR"), "INR")
