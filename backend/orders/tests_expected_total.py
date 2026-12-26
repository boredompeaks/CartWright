"""``expected_total``: checkout refuses to place an order whose total is not
the one the shopper was shown."""

from decimal import Decimal

from django.test import override_settings, tag

from common.testing import ApiTestCase
from orders.models import Order
from orders.tests_tax import TAX_ON, TaxTestCase, _rule
from products.models import StockReservation
from shipping.models import ShippingMethod, ShippingRate


def _rate(amount="50.00"):
    ShippingMethod.objects.all().delete()
    method = ShippingMethod.objects.create(code="standard", name="standard")
    return ShippingRate.objects.create(method=method, amount=Decimal(amount))


class _PlaceMixin:
    def place(self, expected, key="k-1", **overrides):
        body = {"state": "Maharashtra", "pincode": "400001", **overrides}
        if expected is not ...:
            body["expected_total"] = expected
        return self.checkout(idempotency_key=key, **body)

    def assert_refused(self, response, total):
        self.assertEqual(response.status_code, 409, response.content)
        body = response.json()
        self.assertEqual(body["code"], "total_changed")
        self.assertEqual(body["details"], {"total": total, "currency": "INR"})
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)
        cart = self.client.get("/api/v1/store/cart/").json()
        self.assertEqual(cart["items"][0]["quantity"], 2)


@override_settings(COD_ENABLED=True)
@tag("orders")
class ExpectedTotalTests(_PlaceMixin, ApiTestCase):
    def setUp(self):
        self.rate = _rate()
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.seed_session_cart([(self.product, 2)])

    def reprice(self, price):
        variant = self.product.variants.get()
        variant.price = Decimal(price)
        variant.save()

    def test_a_price_rise_is_refused(self):
        self.reprice("600.00")
        for method in ("cod", "prepaid"):
            with self.subTest(method):
                response = self.place("1050.00", payment_method=method)
                self.assert_refused(response, "1250.00")

    def test_a_price_drop_is_refused(self):
        self.reprice("400.00")
        self.assert_refused(self.place("1050.00", payment_method="cod"), "850.00")

    def test_a_shipping_change_is_refused(self):
        self.rate.amount = Decimal("75.00")
        self.rate.save()
        self.assert_refused(self.place("1050.00", payment_method="cod"), "1075.00")

    def test_the_shown_total_places_the_order(self):
        for shown in ("1050.00", "1050"):
            with self.subTest(shown):
                response = self.place(shown, key=f"k-{shown}")
                self.assertIn(response.status_code, (200, 201), response.content)
                self.assertEqual(response.json()["total_amount"], "1050.00")

    def test_without_the_field_checkout_is_unchanged(self):
        self.reprice("600.00")
        response = self.place(..., payment_method="cod")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["total_amount"], "1250.00")

    def test_a_malformed_value_is_refused(self):
        bad = [None, "", " ", "abc", "NaN", "Infinity", "-1.00", "1e3", "1,050.00"]
        bad += ["1050.001", "123456789.00", 1050, 1050.0, True, ["1050.00"], {}]
        for value in bad:
            with self.subTest(value=value):
                response = self.place(value)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("expected_total", response.json()["error"])
        self.assertEqual(Order.objects.count(), 0)

    def assert_replayed(self, method):
        first = self.place("1050.00", payment_method=method)
        self.assertEqual(first.status_code, 201, first.content)
        self.reprice("600.00")
        again = self.place("1050.00", payment_method=method)
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(again.json()["id"], first.json()["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_a_cod_replay_returns_the_order_after_a_price_change(self):
        self.assert_replayed("cod")

    def test_a_prepaid_replay_returns_the_order_after_a_price_change(self):
        self.assert_replayed("prepaid")


@override_settings(COD_ENABLED=True)
@tag("orders")
@TAX_ON
class ExpectedTotalTaxTests(_PlaceMixin, TaxTestCase):
    def test_a_tax_change_is_refused(self):
        _rate()
        self.make_policy(
            rules=[_rule(tax_kind="cgst", rate="9"), _rule(tax_kind="sgst", rate="9")],
            inclusive=False,
        )
        response = self.place("1.00", payment_method="cod")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "total_changed")
        self.assertEqual(Order.objects.count(), 0)
        total = response.json()["details"]["total"]
        placed = self.place(total, payment_method="cod")
        self.assertEqual(placed.status_code, 201, placed.content)
        self.assertGreater(Decimal(placed.json()["tax_amount"]), 0)
