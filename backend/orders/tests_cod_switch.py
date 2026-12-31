"""The COD_ENABLED switch: off refuses every new COD order and hides the offer,
while orders already placed keep their whole lifecycle."""

import os
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.cache import cache
from django.test import override_settings, tag
from rest_framework.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle

from common import notifications
from common.models import AuditEvent
from common.roles import ROLE_SUPPORT
from common.testing import ApiTestCase
from orders.checkout import pricing as checkout_pricing
from orders.models import Order, OrderStatusEvent
from products.models import ProductVariant, StockReservation
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import append_carrier_scan, book_shipment
from shipping.models import ShippingProvider
from shipping.provider import CarrierScan
from tests.test_media_storage import run_settings_import

ESTIMATE = {"state": "Maharashtra", "pincode": "400001", "cod": "1"}
ESTIMATE_URL = "/api/v1/store/shipping/estimate/"
REFUSAL = {
    "error": "Cash on delivery is not available",
    "code": "cod_unavailable",
    "details": {},
}
PRINT_SWITCH = (
    "import dotenv; dotenv.load_dotenv = lambda *a, **k: False; "
    "import config.settings as s; print(s.COD_ENABLED)"
)

cod_off = override_settings(COD_ENABLED=False)
cod_on = override_settings(COD_ENABLED=True)


@tag("orders")
class CodSwitchSettingTests(ApiTestCase):
    def read(self, value):
        env = {"DJANGO_DEBUG": "true", "DJANGO_ENV": "local"}
        if value is not None:
            env["COD_ENABLED"] = value
        with mock.patch.dict(os.environ):
            os.environ.pop("COD_ENABLED", None)
            result = run_settings_import(env, PRINT_SWITCH)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_shipped_default_is_off(self):
        self.assertEqual(self.read(None), "False")

    def test_junk_never_turns_it_on(self):
        for value in ("", " ", "ture", "enabled", "2", "false", "0", "off", "y"):
            with self.subTest(value=value):
                self.assertEqual(self.read(value), "False")

    def test_an_explicit_yes_turns_it_on(self):
        for value in ("true", " TRUE ", "1", "yes", "on"):
            with self.subTest(value=value):
                self.assertEqual(self.read(value), "True")


class _Shopper(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.variant = ProductVariant.objects.get(product=self.product)
        self.guest = self.fresh_client()

    def shoppers(self):
        return (
            ("account", self.client, {}),
            ("guest", self.guest, {"guest_email": "guest@example.com"}),
        )

    def place(self, client, extra, **kwargs):
        return self.checkout(client=client, payment_method="cod", **extra, **kwargs)


@tag("orders")
@cod_off
class CodOffTests(_Shopper):
    def written(self, client):
        cart = client.get("/api/v1/store/cart/").json()
        return (
            Order.objects.count(),
            OrderStatusEvent.objects.count(),
            StockReservation.objects.count(),
            AuditEvent.objects.count(),
            len(mail.outbox),
            [(line["quantity"], line["product"]["id"]) for line in cart["items"]],
        )

    def test_checkout_refuses_a_new_cod_order_and_writes_nothing(self):
        for who, client, extra in self.shoppers():
            with self.subTest(who=who):
                self.seed_session_cart([(self.product, 2)], client=client)
                before = self.written(client)
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.place(client, extra)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), REFUSAL)
                self.assertEqual(self.written(client), before)

    def test_a_refused_cod_order_asks_no_carrier(self):
        self.seed_session_cart([(self.product, 1)])
        with mock.patch.object(checkout_pricing, "adapter_shipping_amount") as carrier:
            response = self.place(self.client, {})
        self.assertEqual(response.json(), REFUSAL)
        carrier.assert_not_called()

    def test_a_loosely_spelled_method_is_refused_too(self):
        self.seed_session_cart([(self.product, 1)])
        response = self.checkout(payment_method=" CoD ")
        self.assertEqual(response.json(), REFUSAL)
        self.assertEqual(Order.objects.count(), 0)

    def test_an_online_order_still_goes_through(self):
        for who, client, extra in self.shoppers():
            with self.subTest(who=who):
                self.seed_session_cart([(self.product, 1)], client=client)
                response = self.checkout(client=client, **extra)
                self.assertEqual(response.status_code, 201, response.content)

    def test_the_quote_offers_nothing_and_asks_no_carrier(self):
        for who, client, _extra in self.shoppers():
            with self.subTest(who=who):
                self.seed_session_cart([(self.product, 1)], client=client)
                with mock.patch.object(
                    checkout_pricing, "adapter_shipping_amount"
                ) as carrier:
                    response = client.get(ESTIMATE_URL, ESTIMATE)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIsNone(response.json()["cod"])
                carrier.assert_not_called()

    def test_a_refused_quote_never_turns_into_a_throttle_message(self):
        rates = {**api_settings.DEFAULT_THROTTLE_RATES, "cart": "1/min"}
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            for _attempt in range(3):
                response = self.client.get(ESTIMATE_URL, ESTIMATE)
                self.assertEqual(response.status_code, 200, response.content)


@tag("orders")
@cod_on
class CodPlacedBeforeSwitchOffTests(_Shopper):
    def placed(self, client=None, extra=None, **kwargs):
        client = client or self.client
        self.seed_session_cart([(self.product, 2)], client=client)
        response = self.place(client, extra or {}, **kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_a_keyed_replay_still_returns_the_order(self):
        for who, client, extra in self.shoppers():
            with self.subTest(who=who):
                key = f"cod-{who}"
                order = self.placed(client, extra, idempotency_key=key)
                with cod_off:
                    # The lost reply: the placed order took the cart with it.
                    empty = self.place(client, extra, idempotency_key=key)
                    self.seed_session_cart([(self.product, 2)], client=client)
                    refilled = self.place(client, extra, idempotency_key=key)
                for response in (empty, refilled):
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual(response.json()["id"], order["id"])
        self.assertEqual(Order.objects.count(), 2)

    def parcel(self, order_id):
        order = Order.objects.get(pk=order_id)
        order.status = "confirmed"
        order.save(update_fields=["status"])
        ShippingProvider.objects.get_or_create(code="fake", defaults={"name": "Fake"})
        shipment = book_shipment(order, FakeShippingAdapter())
        return order, shipment

    def test_delivery_still_collects_the_cash(self):
        placed = self.placed()
        with cod_off:
            order, shipment = self.parcel(placed["id"])
            self.assertEqual(shipment.cod_amount, Decimal("1000.00"))
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("delivered", "cod_collected")
        )

    def test_a_refused_parcel_is_still_recorded(self):
        placed = self.placed()
        with cod_off:
            order, shipment = self.parcel(placed["id"])
            append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")

    def test_staff_can_still_cancel_and_stock_is_released(self):
        placed = self.placed()
        support = User.objects.create_user("support", is_staff=True)
        support.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        staff = self.fresh_client()
        staff.force_authenticate(support)
        with cod_off:
            response = staff.post(f"/api/v1/admin/orders/{placed['id']}/cancel/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Order.objects.get(pk=placed["id"]).status, "cancelled")
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)

    def test_the_placement_mail_still_states_the_cash_due(self):
        self.placed(self.guest, {"guest_email": "guest@example.com"})
        with cod_off:
            notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("pay 1000.00 in cash", mail.outbox[0].body)
