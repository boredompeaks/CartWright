"""#114 slice 4: money on the wire follows the exponent of the row's currency.

The display serializer cluster must never fall back to the hard-coded 2 dp for
an order-denominated amount: a JPY order renders whole yen, a historical KWD
order keeps its fils digit, and INR is byte-identical to before. Store-currency
surfaces (coupon preview) keep the 2 dp fallback.
"""

from decimal import Decimal

from django.test import SimpleTestCase, tag

from orders.models import Order
from orders.serializers import (
    CouponPreviewSerializer,
    MoneyField,
    OrderSerializer,
    money_string,
)

from .tests import OrderTestBase


class MoneyStringTests(SimpleTestCase):
    """Hand literal oracles for the formatter, no rows involved."""

    def test_two_decimal_default_is_unchanged(self):
        self.assertEqual(money_string(Decimal("1000.00")), "1000.00")
        self.assertEqual(money_string(Decimal("0.5")), "0.50")
        self.assertEqual(money_string(Decimal("1000.00"), "INR"), "1000.00")

    def test_zero_decimal_currency_renders_whole_units(self):
        self.assertEqual(money_string(Decimal("1000.00"), "JPY"), "1000")

    def test_three_decimal_currency_keeps_the_fils_digit(self):
        self.assertEqual(money_string(Decimal("1.02"), "KWD"), "1.020")
        self.assertEqual(money_string(Decimal("1.000"), "KWD"), "1.000")

    def test_no_minor_unit_currency_keeps_the_two_decimal_fallback(self):
        self.assertEqual(money_string(Decimal("1.00"), "XAU"), "1.00")

    def test_fractional_currency_amount_is_shown_as_stored_never_rounded(self):
        # A historical JPY row can hold 1000.60: no JPY subunit exists, so the
        # exponent form would display 1001 -- a number the row does not hold.
        self.assertEqual(money_string(Decimal("1000.60"), "JPY"), "1000.60")

    def test_unbound_field_falls_back_to_two_decimals(self):
        self.assertEqual(MoneyField().to_representation(Decimal("1000.00")), "1000.00")


@tag("orders")
class OrderMoneyDisplayTests(OrderTestBase):
    """The real Order/OrderItem rows, re-denominated as a historical row would be."""

    def _historical_order(self, currency, total, item_subtotal):
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(
            currency=currency,
            total_amount=Decimal(total),
            discount_amount=Decimal("0.00"),
            shipping_amount=Decimal("0.00"),
        )
        order.items.update(currency=currency, subtotal=Decimal(item_subtotal))
        order.refresh_from_db()
        return order

    def test_inr_order_keeps_two_decimals(self):
        order = self.create_order()
        data = OrderSerializer(order).data
        self.assertEqual(data["total_amount"], "1000.00")
        self.assertEqual(data["items"][0]["subtotal"], "1000.00")

    def test_jpy_order_renders_whole_yen(self):
        order = self._historical_order("JPY", "1000.00", "1000.00")
        data = OrderSerializer(order).data
        self.assertEqual(data["total_amount"], "1000")
        self.assertEqual(data["discount_amount"], "0")
        self.assertEqual(data["shipping_amount"], "0")
        self.assertEqual(data["items"][0]["subtotal"], "1000")

    def test_historical_kwd_order_keeps_the_fils_digit(self):
        order = self._historical_order("KWD", "1.02", "1.02")
        data = OrderSerializer(order).data
        self.assertEqual(data["total_amount"], "1.020")
        self.assertEqual(data["items"][0]["subtotal"], "1.020")
        # The rendered value parses back to the stored amount: display never
        # invents a different number.
        self.assertEqual(Decimal(data["total_amount"]), order.total_amount)

    def test_list_context_uses_each_rows_currency(self):
        order = self._historical_order("JPY", "1000.00", "1000.00")
        data = OrderSerializer(Order.objects.filter(pk=order.pk), many=True).data
        self.assertEqual(data[0]["total_amount"], "1000")
        self.assertEqual(data[0]["items"][0]["subtotal"], "1000")

    def test_coupon_preview_stays_in_the_store_currency(self):
        data = CouponPreviewSerializer(
            {
                "coupon": "SAVE10",
                "subtotal": Decimal("1000.00"),
                "discount": Decimal("100.00"),
                "final_total": Decimal("900.00"),
            }
        ).data
        self.assertEqual(
            data,
            {
                "coupon": "SAVE10",
                "subtotal": "1000.00",
                "discount": "100.00",
                "final_total": "900.00",
            },
        )
