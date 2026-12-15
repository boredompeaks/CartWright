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

    def test_storage_inexact_minor_amounts_are_refused(self):
        # 1015 fils is 1.015: a 2-dp column cannot hold it, so it must not be
        # stored as the misleading rounded 1.02 (nor 1 fils as 0.00).
        with self.assertRaises(money.StorageInexactError):
            money.from_minor_units(1015, "KWD")
        with self.assertRaises(money.StorageInexactError):
            money.from_minor_units(1, "KWD")
        # Storage-exact amounts still quantize with the shared HALF_EVEN rule.
        self.assertEqual(money.from_minor_units(1020, "KWD"), Decimal("1.02"))
        self.assertEqual(money.from_minor_units(1000, "JPY"), Decimal("1000.00"))
        self.assertEqual(money.from_minor_units(1000, "INR"), Decimal("10.00"))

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


class QuantizeMoneyTests(SimpleTestCase):
    def test_default_and_none_keep_todays_2dp_half_even(self):
        self.assertEqual(money.quantize_money(Decimal("10.00")), Decimal("10.00"))
        self.assertEqual(str(money.quantize_money(Decimal("10.00"))), "10.00")
        self.assertEqual(money.quantize_money(Decimal("0.015")), Decimal("0.02"))
        self.assertEqual(money.quantize_money(Decimal("0.025"), None), Decimal("0.02"))
        self.assertEqual(money.quantize_money(Decimal("2.345")), Decimal("2.34"))

    def test_inr_and_other_2dp_currencies_are_unchanged(self):
        self.assertEqual(
            money.quantize_money(Decimal("10.00"), "INR"), Decimal("10.00")
        )
        self.assertEqual(str(money.quantize_money(Decimal("10.00"), "INR")), "10.00")
        self.assertEqual(
            money.quantize_money(Decimal("10.005"), "INR"), Decimal("10.00")
        )
        self.assertEqual(
            money.quantize_money(Decimal("10.00"), "usd"), Decimal("10.00")
        )
        self.assertEqual(money.quantize_money(Decimal("0.015"), "INR"), Decimal("0.02"))

    def test_jpy_quantizes_to_zero_decimal_places(self):
        self.assertEqual(
            money.quantize_money(Decimal("1000.00"), "JPY"), Decimal("1000")
        )
        self.assertEqual(str(money.quantize_money(Decimal("1000.00"), "JPY")), "1000")
        self.assertEqual(
            money.quantize_money(Decimal("1000.60"), "JPY"), Decimal("1001")
        )
        self.assertEqual(
            money.quantize_money(Decimal("1000.50"), "JPY"), Decimal("1000")
        )
        self.assertEqual(
            money.quantize_money(Decimal("1001.50"), "JPY"), Decimal("1002")
        )

    def test_kwd_quantizes_to_three_decimal_places(self):
        self.assertEqual(
            money.quantize_money(Decimal("1.005"), "KWD"), Decimal("1.005")
        )
        self.assertEqual(str(money.quantize_money(Decimal("1.005"), "KWD")), "1.005")
        self.assertEqual(
            money.quantize_money(Decimal("1.000"), "KWD"), Decimal("1.000")
        )
        self.assertEqual(str(money.quantize_money(Decimal("1.000"), "KWD")), "1.000")
        self.assertEqual(
            money.quantize_money(Decimal("1.0005"), "KWD"), Decimal("1.000")
        )
        self.assertEqual(
            money.quantize_money(Decimal("1.0015"), "KWD"), Decimal("1.002")
        )

    def test_clf_quantizes_to_four_decimal_places(self):
        self.assertEqual(
            money.quantize_money(Decimal("1.23456"), "CLF"), Decimal("1.2346")
        )

    def test_no_minor_unit_and_unknown_codes_fall_back_to_2dp(self):
        self.assertEqual(money.quantize_money(Decimal("1.005"), "XAU"), Decimal("1.00"))
        self.assertEqual(money.quantize_money(Decimal("1.00"), "XAU"), Decimal("1.00"))
        self.assertEqual(money.quantize_money(Decimal("1.005"), "ZZZ"), Decimal("1.00"))
        self.assertEqual(money.quantize_money(Decimal("1.005"), ""), Decimal("1.00"))


class StorageExactTests(SimpleTestCase):
    def test_is_storage_exact_is_numeric_2dp_equality(self):
        self.assertTrue(money.is_storage_exact(Decimal("1.02")))
        self.assertTrue(money.is_storage_exact(Decimal("1.020")))
        self.assertTrue(money.is_storage_exact(Decimal("1000.00")))
        self.assertTrue(money.is_storage_exact(Decimal("1000")))
        self.assertFalse(money.is_storage_exact(Decimal("1.005")))
        self.assertFalse(money.is_storage_exact(Decimal("1.001")))

    def test_quantize_for_storage_returns_2dp_storage_form(self):
        self.assertEqual(money.quantize_for_storage(Decimal("10.00")), Decimal("10.00"))
        self.assertEqual(
            str(money.quantize_for_storage(Decimal("10.00"), "INR")), "10.00"
        )
        self.assertEqual(
            money.quantize_for_storage(Decimal("0.015"), "INR"), Decimal("0.02")
        )
        self.assertEqual(
            money.quantize_for_storage(Decimal("1000.00"), "JPY"), Decimal("1000.00")
        )
        self.assertEqual(
            money.quantize_for_storage(Decimal("1.02"), "KWD"), Decimal("1.02")
        )
        self.assertEqual(
            money.quantize_for_storage(Decimal("1.000"), "KWD"), Decimal("1.00")
        )

    def test_quantize_for_storage_refuses_storage_inexact_amounts(self):
        with self.assertRaises(money.StorageInexactError):
            money.quantize_for_storage(Decimal("1.005"), "KWD")
        with self.assertRaises(money.StorageInexactError):
            money.quantize_for_storage(Decimal("1.2345"), "CLF")
        # StorageInexactError is a ValueError so generic handlers catch it.
        with self.assertRaises(ValueError):
            money.quantize_for_storage(Decimal("1.005"), "KWD")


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
