"""The storefront's COD quote: the estimate answers with what a COD checkout of
this cart would charge, or null when checkout would refuse it."""

from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import override_settings, tag
from rest_framework.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle

from common.testing import ApiTestCase
from orders.checkout import pricing as checkout_pricing
from orders.models import Order
from orders.tests_tax import TAX_ON, TaxTestCase, _rule
from shipping.models import ShippingMethod, ShippingRate

ESTIMATE_URL = "/api/v1/store/shipping/estimate/"


def _rates():
    ShippingMethod.objects.all().delete()
    for code, amount in (("standard", "50.00"), ("express", "90.00")):
        method = ShippingMethod.objects.create(code=code, name=code)
        ShippingRate.objects.create(method=method, amount=Decimal(amount))


class _QuoteMixin:
    def quote(self, **params):
        query = {"state": "Maharashtra", "pincode": "400001", "cod": "1", **params}
        response = self.client.get(ESTIMATE_URL, query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json().get("cod")

    def place_cod(self, **overrides):
        response = self.checkout(
            payment_method="cod", state="Maharashtra", pincode="400001", **overrides
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodQuoteTests(_QuoteMixin, ApiTestCase):
    def setUp(self):
        _rates()
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.seed_session_cart([(self.product, 2)])

    def test_the_quote_is_the_total_the_order_charges(self):
        self.make_coupon(code="TEN")
        self.client.post("/api/v1/store/cart/coupon/", {"code": "TEN"}, format="json")
        # 1000 - 10% + 90 express.
        self.assertEqual(self.quote(shipping_method="express"), {"total": "990.00"})
        order = self.place_cod(shipping_method="express")
        self.assertEqual(order["total_amount"], "990.00")

    def test_a_guest_cart_is_quoted(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        response = guest.get(
            ESTIMATE_URL, {"state": "Maharashtra", "pincode": "400001", "cod": "1"}
        )
        self.assertEqual(response.json()["cod"], {"total": "550.00"})

    def test_the_carrier_is_asked_for_a_cod_rate(self):
        def carrier(*, cod, **_parcel):
            return Decimal("80.00") if cod else Decimal("10.00")

        with mock.patch.object(checkout_pricing, "adapter_shipping_amount", carrier):
            self.assertEqual(self.quote(), {"total": "1080.00"})

    def test_only_the_cod_quote_is_throttled(self):
        rates = {**api_settings.DEFAULT_THROTTLE_RATES, "cart": "1/min"}
        query = {"state": "Maharashtra", "pincode": "400001"}
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            self.quote()
            refused = self.client.get(ESTIMATE_URL, {**query, "cod": "1"})
            self.assertEqual(refused.status_code, 429, refused.content)
            self.assertEqual(self.client.get(ESTIMATE_URL, query).status_code, 200)

    def test_quoting_writes_nothing(self):
        self.quote()
        self.assertEqual(Order.objects.count(), 0)
        cart = self.client.get("/api/v1/store/cart/").json()
        self.assertEqual(cart["items"][0]["quantity"], 2)

    def test_the_cap_is_judged_on_the_charged_total(self):
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("1050.00")):
            self.assertEqual(self.quote(), {"total": "1050.00"})
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("1049.99")):
            self.assertIsNone(self.quote())
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("0.00")):
            self.assertIsNone(self.quote())

    def test_no_quote_where_checkout_would_refuse(self):
        self.assertIsNone(self.quote(pincode="000000"))
        self.assertIsNone(self.quote(shipping_method="drone"))
        self.product.is_active = False
        self.product.save()
        self.assertIsNone(self.quote())

    def test_no_quote_without_a_cart(self):
        response = self.fresh_client().get(
            ESTIMATE_URL, {"state": "Maharashtra", "pincode": "400001", "cod": "1"}
        )
        self.assertIsNone(response.json()["cod"])

    def test_only_a_cod_request_is_priced_and_it_is_not_cached(self):
        query = {"state": "Maharashtra", "pincode": "400001"}
        plain = self.client.get(ESTIMATE_URL, query)
        self.assertNotIn("cod", plain.json())
        priced = self.client.get(ESTIMATE_URL, {**query, "cod": "1"})
        self.assertEqual(priced["Cache-Control"], "private, no-store")


@override_settings(COD_ENABLED=True)
@tag("orders")
@TAX_ON
class CodQuoteTaxTests(_QuoteMixin, TaxTestCase):
    def test_exclusive_tax_is_in_the_quote(self):
        _rates()
        self.make_policy(
            rules=[_rule(tax_kind="cgst", rate="9"), _rule(tax_kind="sgst", rate="9")],
            inclusive=False,
        )
        quoted = self.quote()
        order = self.place_cod()
        self.assertEqual(quoted, {"total": order["total_amount"]})
        self.assertGreater(Decimal(order["tax_amount"]), 0)
