import hashlib
import hmac
import json
import os
import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import razorpay
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    transaction,
)
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from cart.models import Cart, CartItem
from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.money import to_minor_units
from common.roles import ROLE_FINANCE, ROLE_SUPPORT
from common.testing import (
    TEST_RAZORPAY_KEY_ID,
    ApiTestCase,
    covering_indexes,
    redundant_covering_indexes,
)
from config.settings import _env_currency
from orders import events as order_events
from orders import state as order_state
from orders.admin import OrderAdmin
from orders.inventory import CouponUsageExceeded, commit_order_sale
from orders.models import Coupon, Order, OrderItem, OrderStatusEvent, PaymentEvent
from orders.serializers import OrderItemSerializer, OrderSerializer
from orders.views import payment as payment_views
from orders.views.checkout import _mint_order_reservations, apply_coupon
from orders.views.payment import create_payment
from products.models import Product, StockMovement, StockReservation
from shipping.models import ShippingMethod, ShippingRate


class OrderTestBase(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        _, self.token = self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.cart_data = self.seed_session_cart([(self.product, 2)])

    def create_order(self, coupon=None, product=None, quantity=2):
        payload = {}
        if coupon is not None:
            payload["coupon_code"] = coupon.code
        res = self.checkout(**payload)
        self.assertEqual(res.status_code, 201, res.data)
        return Order.objects.get(id=res.data["id"])


def _attach_order_item(order, product, quantity=1):
    """Give an ORM-created order the checkout lines the real checkout flow always leaves behind: shipped orders require items."""
    return OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        price=product.price,
        quantity=quantity,
        subtotal=product.price * quantity,
    )


@tag("orders")
class CurrencyStoreConfigTests(OrderTestBase):
    def test_new_order_and_items_default_to_store_currency(self):
        order = self.create_order()

        self.assertEqual(order.currency, "INR")
        items = list(order.items.all())
        self.assertTrue(items)
        for item in items:
            self.assertEqual(item.currency, "INR")
        # The label rides the money; it never replaces the Decimal amounts.
        self.assertIsInstance(order.total_amount, Decimal)
        self.assertIsInstance(order.discount_amount, Decimal)

    def test_setting_override_changes_currency_of_new_rows(self):
        with override_settings(DEFAULT_CURRENCY="USD"):
            order = Order.objects.create(
                user=self.buyer,
                full_name="B",
                phone="1",
                address="a",
                city="c",
                state="s",
                pincode="1",
                total_amount=Decimal("10.00"),
            )
            item = OrderItem.objects.create(
                order=order,
                product=self.product,
                product_name=self.product.name,
                price=self.product.price,
                quantity=1,
                subtotal=self.product.price,
            )

        self.assertEqual(order.currency, "USD")
        self.assertEqual(item.currency, "USD")

    def test_checkout_mints_rows_in_the_configured_currency(self):
        with override_settings(DEFAULT_CURRENCY="EUR"):
            order = self.create_order()

        self.assertEqual(order.currency, "EUR")
        for item in order.items.all():
            self.assertEqual(item.currency, "EUR")

    def test_gateway_payload_uses_the_order_currency(self):
        with override_settings(DEFAULT_CURRENCY="USD"):
            order = self.create_order()
        client_mock = self.razorpay_mock(order_id="order_USD001")

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["currency"], "USD")
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 100000,
                "currency": "USD",
                "receipt": f"order_{order.id}_100000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )

    def test_recorded_currency_is_frozen_against_later_setting_changes(self):
        order = self.create_order()
        with override_settings(DEFAULT_CURRENCY="USD"):
            order.refresh_from_db()

        # Existing rows keep the currency they were minted with; the setting only ever steers new
        # rows.
        self.assertEqual(order.currency, "INR")


class DefaultCurrencySettingTests(SimpleTestCase):
    def test_valid_code_is_normalised_to_uppercase(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "usd"}):
            self.assertEqual(_env_currency("DEFAULT_CURRENCY", "INR"), "USD")

    def test_malformed_code_falls_back_with_warning(self):
        with mock.patch.dict(os.environ, {"DEFAULT_CURRENCY": "rupees"}):
            with self.assertLogs("config.settings", level="WARNING") as logs:
                self.assertEqual(_env_currency("DEFAULT_CURRENCY", "INR"), "INR")
        self.assertIn("RUPEES", logs.output[0])

    def test_missing_code_uses_the_documented_default(self):
        env = {k: v for k, v in os.environ.items() if k != "DEFAULT_CURRENCY"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(_env_currency("DEFAULT_CURRENCY", "INR"), "INR")


@tag("orders")
class CurrencyBackfillMigrationTests(TransactionTestCase):
    def test_0008_backfills_preexisting_rows_to_inr(self):
        call_command("migrate", "orders", "0007", verbosity=0, interactive=False)
        user_id = User.objects.create_user(
            "backfill", "backfill@example.com", "S3cure-Passphrase!"
        ).id
        # The columns do not exist at 0007, so raw SQL reproduces exactly what a pre-currency store
        # had.
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO orders_order (user_id, full_name, phone, address,"
                " city, state, pincode, status, discount_amount, total_amount,"
                " created_at, updated_at)"
                " VALUES (%s, 'Backfill', '1', 'a', 'c', 's', '1', 'pending',"
                " 0, 100.00, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                [user_id],
            )
            cursor.execute(
                "INSERT INTO orders_orderitem (order_id, product_id, product_name,"
                " sku, variant_name, price, quantity, subtotal)"
                " VALUES ((SELECT MAX(id) FROM orders_order), NULL, 'Legacy',"
                " '', 'Legacy', 100.00, 1, 100.00)"
            )

        # Restore leg must be a full migrate: the backwards leg strips every app outside the orders
        # closure, so an orders-scoped forward leg would leave the shared test database stripped.
        call_command("migrate", verbosity=0, interactive=False)

        order = Order.objects.get(full_name="Backfill")
        self.assertEqual(order.currency, "INR")
        items = list(order.items.all())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].currency, "INR")


@tag("orders")
class CurrencyExposureTests(OrderTestBase):
    def test_order_currency_exposed_read_only_in_order_serializer(self):
        self.assertIn("currency", OrderSerializer.Meta.fields)
        self.assertIn("currency", OrderSerializer.Meta.read_only_fields)

        order = self.create_order()

        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["results"][0]["currency"], "INR")
        self.assertEqual(res.data["results"][0]["id"], order.id)

    def test_checkout_replay_and_item_bodies_carry_the_currency(self):
        self.assertIn("currency", OrderItemSerializer.Meta.fields)
        self.assertIn("currency", OrderItemSerializer.Meta.read_only_fields)

        checkout = self.checkout(idempotency_key="currency-replay-checkout")
        self.assertEqual(checkout.status_code, 201, checkout.data)
        self.assertEqual(checkout.data["currency"], "INR")
        self.assertEqual(checkout.data["items"][0]["currency"], "INR")

        replay = self.checkout(idempotency_key="currency-replay-checkout")
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["currency"], "INR")

    def test_default_currency_override_propagates_through_serialization(self):
        with override_settings(DEFAULT_CURRENCY="USD"):
            order = self.create_order()

        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["results"][0]["id"], order.id)
        self.assertEqual(res.data["results"][0]["currency"], "USD")
        self.assertEqual(res.data["results"][0]["items"][0]["currency"], "USD")

    def test_admin_list_display_and_read_only_detail_surface_currency(self):
        self.assertIn("currency", OrderAdmin.list_display)
        self.assertIn("currency", OrderAdmin.readonly_fields)
        payment_fieldset = dict(OrderAdmin.fieldsets)[
            "Payment (server-computed — read only)"
        ]
        self.assertIn("currency", payment_fieldset["fields"])

        order = self.create_order()

        User.objects.create_superuser(
            "opsboss", "ops@example.com", "S3cure-Passphrase!"
        )
        self.client.login(username="opsboss", password="S3cure-Passphrase!")
        changelist = self.client.get("/admin/orders/order/")
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "Currency")
        change_page = self.client.get(f"/admin/orders/order/{order.id}/change/")
        self.assertEqual(change_page.status_code, 200)
        self.assertContains(change_page, "INR")


@tag("orders")
class ApplyCouponTests(OrderTestBase):
    def _preview(self, code):
        return self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": code}, format="json"
        )

    # Every rejection shares one uniform body so coupon existence and validation state never leak to
    # callers probing the code space.
    def test_coupon_rejections_are_uniform(self):
        cases = [
            ("unknown", "SAVE404"),
            ("inactive", self.make_coupon(code="DEAD", active=False).code),
            (
                "expired",
                self.make_coupon(
                    code="OLD", valid_until=timezone.now() - timedelta(minutes=1)
                ).code,
            ),
            (
                "not-yet-valid",
                self.make_coupon(
                    code="FUTURE", valid_from=timezone.now() + timedelta(days=1)
                ).code,
            ),
            (
                "usage-limit",
                self.make_coupon(code="MAXED", usage_limit=5, used_count=5).code,
            ),
            (
                "min-order",
                self.make_coupon(code="BIGSPEND", minimum_order_amount="5000").code,
            ),
        ]
        for name, code in cases:
            with self.subTest(case=name):
                res = self._preview(code)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(
                    res.data,
                    {
                        "error": "Invalid coupon code",
                        "code": "validation_error",
                        "details": {},
                    },
                )

    def test_missing_code_rejected(self):
        res = self.client.post("/api/v1/store/orders/apply-coupon/", {}, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Coupon code is required")

    def test_cartless_caller_learns_nothing_about_coupon_existence(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        fresh = self.fresh_client()
        known = fresh.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "SAVE10"}, format="json"
        )
        unknown = fresh.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "SAVE404"}, format="json"
        )
        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data, unknown.data)
        self.assertEqual(known.data["error"], "Cart not found")

    def test_coupon_code_matched_case_insensitively(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        res = self._preview("save10")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["coupon"], "SAVE10")

    def test_percentage_discount_capped_by_maximum_discount(self):
        self.make_coupon(code="HALFCAP", discount_value="50", maximum_discount="300")
        res = self._preview("HALFCAP")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["subtotal"], "1000.00")
        self.assertEqual(res.data["discount"], "300.00")
        self.assertEqual(res.data["final_total"], "700.00")

        self.make_coupon(code="HALF", discount_value="50")
        res = self._preview("HALF")
        self.assertEqual(res.data["discount"], "500.00")
        self.assertEqual(res.data["final_total"], "500.00")

    def test_fixed_discount_clamped_to_subtotal(self):
        self.make_coupon(code="FLAT1500", discount_type="fixed", discount_value="1500")
        res = self._preview("FLAT1500")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["discount"], "1000.00")
        self.assertEqual(res.data["final_total"], "0.00")

        self.make_coupon(code="FLAT40", discount_type="fixed", discount_value="40")
        res = self._preview("FLAT40")
        self.assertEqual(res.data["discount"], "40.00")
        self.assertEqual(res.data["final_total"], "960.00")

    def test_free_shipping_coupon_grants_no_merchandise_discount(self):
        self.make_coupon(
            code="FREESHIP",
            discount_type="free_shipping",
            discount_value="50",
        )
        res = self._preview("FREESHIP")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["subtotal"], "1000.00")
        self.assertEqual(res.data["discount"], "0.00")
        self.assertEqual(res.data["final_total"], "1000.00")

    def test_free_shipping_coupon_still_honours_the_minimum_order_amount(self):
        self.make_coupon(
            code="FREESHIPBIG",
            discount_type="free_shipping",
            minimum_order_amount="5000",
        )
        res = self._preview("FREESHIPBIG")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Invalid coupon code")

    def test_preview_without_session_or_cart(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        res = self.fresh_client().post(
            "/api/v1/store/orders/apply-coupon/", {"code": "SAVE10"}, format="json"
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Cart not found")


@tag("orders")
class ApplyCouponThrottleTests(OrderTestBase):
    """Every public mutating endpoint gets a throttle scope; the coupon preview is the brute-force surface."""

    def _preview(self, code):
        return self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": code}, format="json"
        )

    def test_coupon_scope_and_rate_are_configured(self):
        self.assertEqual(apply_coupon.view_class.throttle_scope, "coupon")
        self.assertIn(ScopedRateThrottle, apply_coupon.view_class.throttle_classes)
        self.assertIn("coupon", api_settings.DEFAULT_THROTTLE_RATES)

    def test_rate_limit_engages_when_budget_spent(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["coupon"] = "2/min"
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            self.assertEqual(self._preview("SAVE10").status_code, 200)
            self.assertEqual(self._preview("SAVE10").status_code, 200)
            throttled = self._preview("SAVE10")
        self.assertEqual(throttled.status_code, 429, throttled.data)

    def test_rejections_consume_the_same_budget_as_successes(self):
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["coupon"] = "2/min"
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            self.assertEqual(self._preview("GHOST404").status_code, 400)
            self.assertEqual(self._preview("GHOST404").status_code, 400)
            throttled = self._preview("GHOST404")
        self.assertEqual(throttled.status_code, 429, throttled.data)

    def test_one_client_bursts_429_while_another_client_keeps_its_budget(self):
        # Deployed chain: client -> Cloudflare edge -> nginx. Rotating the
        # edge address or prefixing a spoofed XFF entry must not mint a fresh
        # budget for the same client; a different client is unaffected.
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["coupon"] = "2/min"
        client_a = self.fresh_client()
        client_b = self.fresh_client()

        def preview(client, forwarded_for):
            return client.post(
                "/api/v1/store/orders/apply-coupon/",
                {"code": "GHOST404"},
                format="json",
                REMOTE_ADDR="10.0.0.5",
                HTTP_X_FORWARDED_FOR=forwarded_for,
            )

        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            with override_settings(
                REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": 2}
            ):
                cache.clear()
                for forwarded_for in (
                    "203.0.113.7, 198.41.128.1",
                    # Spoofed prefix + a different Cloudflare edge address.
                    "1.2.3.4, 203.0.113.7, 198.41.128.99",
                ):
                    with self.subTest(forwarded_for=forwarded_for):
                        self.assertNotEqual(
                            preview(client_a, forwarded_for).status_code, 429
                        )
                throttled = preview(client_a, "203.0.113.7, 198.41.128.2")
                self.assertEqual(throttled.status_code, 429, throttled.data)
                self.assertIn("Retry-After", throttled.headers)
                self.assertNotEqual(
                    preview(client_b, "203.0.113.8, 198.41.128.1").status_code, 429
                )


@tag("orders")
class MoneyWireFormatTests(OrderTestBase):
    """Every money value in the coupon preview and checkout responses is a 2-dp string in the RENDERED JSON, never a float."""

    TWO_DP = r"^-?\d+\.\d{2}$"

    def _rendered(self, response):
        response.render()
        return response.content.decode(), json.loads(response.content)

    def _wire(self, response):
        """The bytes a client receives, parsed. An error response has already been rewritten by the envelope middleware, so response.content IS the wire; render() would judge this test's own serialization."""
        text = response.content.decode()
        return text, json.loads(text)

    def test_minimum_order_rejection_details_money_is_two_decimal_strings(self):
        self.make_coupon(code="BIGSPEND", minimum_order_amount="5000")
        response = self.checkout(coupon_code="BIGSPEND")
        self.assertEqual(response.status_code, 400, response.data)

        text, payload = self._wire(response)
        self.assertEqual(payload["error"], "Minimum order amount is required")
        value = payload["details"]["minimum_order_amount"]
        self.assertIsInstance(value, str, f"details value rendered as {type(value)}")
        self.assertRegex(value, self.TWO_DP)
        self.assertEqual(value, "5000.00")
        self.assertIn('"minimum_order_amount":"5000.00"', text)
        self.assertNotIn('"minimum_order_amount":5000.0', text)
        self.assertEqual(Order.objects.count(), 0)

    def test_preview_money_is_two_decimal_strings_on_the_wire(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        response = self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "SAVE10"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)

        text, payload = self._rendered(response)
        expected = {
            "subtotal": "1000.00",
            "discount": "100.00",
            "final_total": "900.00",
        }
        for key, value in expected.items():
            self.assertIsInstance(
                payload[key], str, f"{key} rendered as {type(payload[key])}"
            )
            self.assertRegex(payload[key], self.TWO_DP)
            self.assertEqual(payload[key], value)
            self.assertIn(f'"{key}":"{value}"', text)
        self.assertNotIn('"subtotal":1000.0', text)
        self.assertNotIn('"final_total":900.0', text)

    def test_checkout_money_is_two_decimal_strings_on_the_wire(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        response = self.checkout(coupon_code="SAVE10")
        self.assertEqual(response.status_code, 201, response.data)

        text, payload = self._rendered(response)
        order_money = {
            "discount_amount": "100.00",
            "total_amount": "900.00",
            "shipping_amount": "0.00",
        }
        for key, value in order_money.items():
            self.assertIsInstance(
                payload[key], str, f"{key} rendered as {type(payload[key])}"
            )
            self.assertRegex(payload[key], self.TWO_DP)
            self.assertEqual(payload[key], value)
            self.assertIn(f'"{key}":"{value}"', text)

        self.assertEqual(len(payload["items"]), 1)
        item = payload["items"][0]
        item_money = {"price": "500.00", "subtotal": "1000.00"}
        for key, value in item_money.items():
            self.assertIsInstance(
                item[key], str, f"items[0].{key} rendered as {type(item[key])}"
            )
            self.assertRegex(item[key], self.TWO_DP)
            self.assertEqual(item[key], value)
            self.assertIn(f'"{key}":"{value}"', text)

        self.assertNotIn('"subtotal":1000.0', text)
        self.assertNotIn('"total_amount":900.0', text)

        order = Order.objects.get(id=payload["id"])
        self.assertIsInstance(order.total_amount, Decimal)
        self.assertEqual(order.total_amount, Decimal("900.00"))
        item_row = order.items.get()
        self.assertIsInstance(item_row.subtotal, Decimal)
        self.assertEqual(item_row.subtotal, Decimal("1000.00"))


@tag("orders")
class CheckoutTests(OrderTestBase):
    def test_f11_rounding_parity_between_preview_and_checkout(self):
        self.make_product(name="Grand Cru", price="1999.99", stock=5)
        self.seed_session_cart([])
        product = Product.objects.get(name="Grand Cru")
        CartItem.objects.create(
            cart=self.current_cart(),
            product=product,
            quantity=1,
        )
        coupon = self.make_coupon(code="PCT30", discount_value="30")

        preview = self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "PCT30"}, format="json"
        )
        order = self.create_order(coupon=coupon)

        self.assertEqual(
            Decimal(preview.data["discount"]),
            order.discount_amount,
            f"preview={preview.data['discount']} stored={order.discount_amount}",
        )

    def test_rounding_parity_holds_for_clean_amounts(self):
        coupon = self.make_coupon(code="PCT10", discount_value="10")
        preview = self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "PCT10"}, format="json"
        )
        order = self.create_order(coupon=coupon)
        self.assertEqual(Decimal(preview.data["discount"]), order.discount_amount)
        self.assertEqual(Decimal(preview.data["final_total"]), order.total_amount)

    def test_total_computed_server_side_client_amounts_ignored(self):
        other = self.make_user("someone")
        coupon = self.make_coupon(code="PCT10", discount_value="10")

        res = self.checkout(
            coupon_code="pct10",
            total_amount="1.00",
            discount_amount="999.99",
            status="delivered",
            user=other.id,
        )

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.total_amount, Decimal("900.00"))
        self.assertEqual(order.discount_amount, Decimal("100.00"))
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.user, self.buyer)
        self.assertEqual(order.coupon, coupon)
        item = OrderItem.objects.get(order=order)
        self.assertEqual(item.price, Decimal("500.00"))
        self.assertEqual(item.subtotal, Decimal("1000.00"))
        self.assertEqual(item.product_name, "Rose Aurum")

    def test_item_rows_snapshot_each_cart_line(self):
        other = self.make_product(name="Oud Royale", price="250.00", stock=4)
        self.seed_session_cart([])
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=other, quantity=3)

        order = self.create_order()
        rows = {row.product_name: row for row in order.items.all()}
        self.assertEqual(rows["Rose Aurum"].subtotal, Decimal("1000.00"))
        self.assertEqual(rows["Oud Royale"].subtotal, Decimal("750.00"))
        self.assertEqual(order.total_amount, Decimal("1750.00"))
        self.assertEqual(order.discount_amount, Decimal("0.00"))

    def test_missing_required_field_returns_400_naming_field(self):
        for field in ("full_name", "phone", "address", "city", "state", "pincode"):
            with self.subTest(field=field):
                payload = self.checkout_payload()
                payload.pop(field)
                res = self.client.post(
                    "/api/v1/store/orders/checkout/",
                    payload,
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="missing-field-checkout",
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], f"{field} is required")

    def test_blank_required_field_rejected(self):
        res = self.checkout(phone="")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "phone is required")
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_requires_a_cart_and_an_owner(self):
        client = self.fresh_client()
        self.api_login("buyer", client=client)
        self.current_cart(client).delete()
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cartless-checkout",
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Cart not found")

        # [T-20261120-004] The anonymous caller is no longer refused at the
        # door: the guest identity is now required input, and a submission
        # without it is a validation 400 before any row exists.
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        res = guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="guest-no-email-checkout",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "guest_email is required")
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_with_empty_cart_rejected(self):
        cart = self.current_cart()
        cart.items.all().delete()
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Cart is empty")


@tag("orders")
class CheckoutStockGateTests(OrderTestBase):
    """The scan gate is advisory (raw on-hand, 400); reservation-time ATS under product locks is authoritative at checkout, and the sale writer re-checks ATS as the late-capture backstop."""

    def test_insufficient_stock_at_creation_returns_400_without_side_effects(self):
        self.product.variants.update(stock=1)

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            'Not enough stock for "Rose Aurum" (requested 2, only 1 in stock). '
            "Reduce the quantity or remove the item to continue.",
        )
        self.assertEqual(
            res.data["details"]["products"],
            [{"name": "Rose Aurum", "requested": 2, "available": 1}],
        )
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        cart = self.current_cart()
        self.assertEqual(cart.items.get().quantity, 2)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 1)
        self.assertEqual(self.product.stock, 10)

    def test_zero_stock_line_rejected(self):
        self.product.variants.update(stock=0)

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Rose Aurum", res.data["error"])
        self.assertEqual(Order.objects.count(), 0)

    def test_exact_remaining_stock_succeeds(self):
        self.product.variants.update(stock=2)

        res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.items.get().quantity, 2)

    def test_safety_stock_narrows_available_to_sell_at_reservation(self):
        self.product.variants.update(stock=2)
        Product.objects.filter(pk=self.product.pk).update(safety_stock=1)

        res = self.checkout()

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["error"],
            "An item is no longer available in the requested quantity",
        )
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)

    def test_quantity_equal_to_available_with_safety_stock_succeeds(self):
        # stock 3 - safety 1 = ATS 2, exactly the seeded cart quantity.
        self.product.variants.update(stock=3)
        Product.objects.filter(pk=self.product.pk).update(safety_stock=1)

        res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.items.get().quantity, 2)
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, StockReservation.Status.ACTIVE)
        self.assertEqual(hold.quantity, 2)

    def test_a_second_checkout_is_refused_when_holds_exhaust_ats(self):
        self.product.variants.update(stock=2)
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)

        other = self.make_user("other")
        client = self.fresh_client()
        self.api_login("other", client=client)
        self.seed_session_cart([(self.product, 2)], client=client)

        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="stock-gate-second-checkout",
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(
            StockReservation.objects.filter(
                status=StockReservation.Status.ACTIVE
            ).count(),
            1,
        )
        self.assertFalse(Order.objects.filter(user=other).exists())

    def test_one_bad_line_names_only_the_bad_product(self):
        second = self.make_product(name="Oud Royale", price="250.00", stock=4)
        self.seed_session_cart([])
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=second, quantity=1)
        self.product.variants.update(stock=1)

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Rose Aurum", res.data["error"])
        self.assertNotIn("Oud Royale", res.data["error"])
        self.assertEqual(
            res.data["details"]["products"],
            [{"name": "Rose Aurum", "requested": 2, "available": 1}],
        )
        self.assertEqual(Order.objects.count(), 0)

    def test_multiple_bad_lines_listed_in_error(self):
        second = self.make_product(name="Oud Royale", price="250.00", stock=4)
        self.seed_session_cart([])
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=second, quantity=3)
        self.product.variants.update(stock=1)
        second.variants.update(stock=2)

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Rose Aurum", res.data["error"])
        self.assertIn("Oud Royale", res.data["error"])
        self.assertIn("remove these items", res.data["error"])
        self.assertEqual(
            {row["name"] for row in res.data["details"]["products"]},
            {"Rose Aurum", "Oud Royale"},
        )
        self.assertEqual(Order.objects.count(), 0)


@tag("orders")
class CheckoutDedupTests(OrderTestBase):
    """The accidental double-click retry resubmits a byte-identical payload against an unchanged cart, so identical still-payable pending submissions collapse onto the first order."""

    def test_double_click_resubmission_replays_the_same_order(self):
        first = self.checkout(idempotency_key="double-click-checkout")
        self.assertEqual(first.status_code, 201, first.data)

        second = self.checkout(idempotency_key="double-click-checkout")

        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["id"], first.data["id"])
        self.assertEqual(second.data["total_amount"], first.data["total_amount"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderItem.objects.count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            1,
        )

    def test_replayed_order_is_the_one_that_gets_paid(self):
        self.checkout(idempotency_key="replayed-paid-checkout")
        replay = self.checkout(idempotency_key="replayed-paid-checkout")
        self.assertEqual(replay.status_code, 200, replay.data)

        client_mock = self.razorpay_mock()
        payment = self.client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": replay.data["id"]},
            format="json",
        )
        self.assertEqual(payment.status_code, 200, payment.data)
        client_mock.order.create.assert_called_once()

    def test_different_user_with_identical_cart_still_gets_own_order(self):
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)

        self.make_user("other")
        other_client = self.fresh_client()
        self.api_login("other", client=other_client)
        self.seed_session_cart([(self.product, 2)], client=other_client)
        res = other_client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="other-user-checkout",
        )

        # The guard is keyed per user: two buyers racing the same stock keep two orders, and the
        # oversell decision stays at verify.
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotEqual(res.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)

    def test_deliberately_different_payload_creates_new_order(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)

        recouponed = self.checkout(coupon_code="SAVE10")
        self.assertEqual(recouponed.status_code, 201, recouponed.data)
        self.assertNotEqual(recouponed.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)
        recouponed_order = Order.objects.get(pk=recouponed.data["id"])
        self.assertEqual(recouponed_order.coupon.code, "SAVE10")

        # A deliberate shipping change is a new purchase, not a retry.
        moved = self.checkout(city="Pune")
        self.assertEqual(moved.status_code, 201, moved.data)
        self.assertEqual(Order.objects.count(), 3)

    def test_changed_cart_lines_create_new_order(self):
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)
        other = self.make_product(name="Oud Royale", price="250.00", stock=4)
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=other, quantity=1)

        res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotEqual(res.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)

    def test_window_expiry_allows_a_genuine_reorder(self):
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)
        Order.objects.filter(pk=first.data["id"]).update(
            created_at=timezone.now()
            - timedelta(seconds=settings.CHECKOUT_DEDUP_WINDOW_SECONDS + 60)
        )

        res = self.checkout()

        # The guard bounds the accidental window only; it must never permanently block an identical
        # second purchase.
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotEqual(res.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)

    def test_settled_order_does_not_block_a_new_identical_checkout(self):
        first = self.checkout()
        self.assertEqual(first.status_code, 201, first.data)
        settled = Order.objects.get(pk=first.data["id"])
        settled.status = "confirmed"
        settled.razorpay_payment_id = "pay_SETTLED"
        settled.save(update_fields=["status", "razorpay_payment_id"])

        res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotEqual(res.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)


@tag("orders")
class CreatePaymentTests(OrderTestBase):
    def test_payment_creation_mocked_razorpay(self):
        client_mock = self.razorpay_mock(order_id="order_TEST001")
        order = self.create_order()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["razorpay_order_id"], "order_TEST001")
        self.assertEqual(res.data["amount"], 100000)
        self.assertEqual(res.data["amount_in_rupees"], Decimal("1000.00"))
        self.assertEqual(res.data["currency"], "INR")
        self.assertEqual(
            res.data["key_id"], TEST_RAZORPAY_KEY_ID
        )  # dummy, never the real key
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 100000,
                "currency": "INR",
                "receipt": f"order_{order.id}_100000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )
        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, "order_TEST001")

    def test_payment_amount_uses_the_order_currency_minor_unit(self):
        client_mock = self.razorpay_mock(order_id="order_JPY001")
        order = self.create_order()
        # A historical row can carry a currency the store no longer accepts
        # at boot; its conversion must still use that currency's exponent.
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["amount"], 1000)
        self.assertEqual(res.data["currency"], "JPY")
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 1000,
                "currency": "JPY",
                "receipt": f"order_{order.id}_1000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )

    def test_a_legacy_intent_in_a_non_two_decimal_currency_is_replaced(self):
        client_mock = self.razorpay_mock(order_id="order_JPY_NEW")
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_id="order_LEGACY"
        )
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        again = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["amount"], 1000)
        self.assertEqual(res.data["razorpay_order_id"], "order_JPY_NEW")
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["amount"], 1000)
        self.assertEqual(again.data["razorpay_order_id"], "order_JPY_NEW")
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 1000,
                "currency": "JPY",
                "receipt": f"order_{order.id}_1000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )
        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, "order_JPY_NEW")
        self.assertEqual(order.razorpay_order_minor_units, 1000)

    def test_a_fractional_zero_decimal_total_cannot_be_paid(self):
        client_mock = self.razorpay_mock()
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", total_amount=Decimal("1000.49")
        )
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        client_mock.order.create.assert_not_called()
        order.refresh_from_db()
        self.assertIsNone(order.razorpay_order_id)

    def test_a_two_decimal_legacy_intent_without_a_marker_is_reused(self):
        client_mock = self.razorpay_mock()
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(razorpay_order_id="order_LEGACY")
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["amount"], 100000)
        self.assertEqual(res.data["razorpay_order_id"], "order_LEGACY")
        client_mock.order.create.assert_not_called()

    def test_payment_creation_reuses_existing_razorpay_order_id(self):
        client_mock = self.razorpay_mock()
        order = self.create_order()

        first = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        second = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.data["razorpay_order_id"], second.data["razorpay_order_id"]
        )
        client_mock.order.create.assert_called_once()

    def test_payment_requires_order_id(self):
        self.razorpay_mock()
        res = self.client.post("/api/v1/store/orders/payment/", {}, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "order_id is required")

    def test_payment_unknown_order_404(self):
        self.razorpay_mock()
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": 999999}, format="json"
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Order not found")

    def test_payment_for_another_users_order_404(self):
        client_mock = self.razorpay_mock()
        other = self.make_user("seller")
        other_order = Order.objects.create(
            user=other,
            full_name="S",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": other_order.id}, format="json"
        )
        self.assertEqual(res.status_code, 404, res.data)
        client_mock.order.create.assert_not_called()

    def test_payment_rejected_for_non_pending_order(self):
        self.razorpay_mock()
        order = self.create_order()
        order.status = "confirmed"
        order.save(update_fields=["status"])

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "This order cannot be paid")


@tag("orders")
class CreatePaymentThrottleTests(OrderTestBase):
    """Minting a payment intent is a public mutating endpoint, so it carries its own throttle scope with an env-driven rate."""

    def test_payment_scope_and_rate_are_configured(self):
        self.assertEqual(create_payment.view_class.throttle_scope, "payment")
        self.assertIn(ScopedRateThrottle, create_payment.view_class.throttle_classes)
        self.assertIn("payment", api_settings.DEFAULT_THROTTLE_RATES)
        # Default budget when PAYMENT_THROTTLE_RATE is unset in the env.
        self.assertEqual(api_settings.DEFAULT_THROTTLE_RATES["payment"], "10/min")

    def test_rate_limit_engages_when_budget_spent(self):
        self.razorpay_mock()
        order = self.create_order()
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["payment"] = "1/min"
        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )
            throttled = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )
            cache.clear()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(throttled.status_code, 429, throttled.data)


@tag("orders")
class CreatePaymentAtomicityTests(OrderTestBase):
    """The unlocked pre-check is not the concurrency authority: the unique constraint on razorpay_order_id is, backed by a locked atomic write and an IntegrityError retry."""

    def _flaky_save(self, fail_times):
        """Order.save that raises IntegrityError for the first fail_times calls, then delegates to the real save; a plain function so instance binding keeps working under patch."""
        real_save = Order.save
        calls = []

        def save(instance, *args, **kwargs):
            calls.append(instance.pk)
            if len(calls) <= fail_times:
                raise IntegrityError(
                    "UNIQUE constraint failed: orders_order.razorpay_order_id"
                )
            return real_save(instance, *args, **kwargs)

        return save, calls

    def test_persist_retries_after_a_unique_violation(self):
        client_mock = self.razorpay_mock(order_id="order_RETRY01")
        order = self.create_order()
        flaky_save, calls = self._flaky_save(fail_times=1)

        with mock.patch.object(Order, "save", flaky_save):
            res = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["razorpay_order_id"], "order_RETRY01")
        self.assertEqual(len(calls), 2)
        # The retry reuses this request's mint instead of minting a second
        # gateway order to orphan (#111 C2, Devin review on #178).
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 100000,
                "currency": "INR",
                "receipt": f"order_{order.id}_100000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )
        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, "order_RETRY01")
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).count(),
            1,
        )

    def test_persist_exhausted_retries_reraise_the_violation(self):
        self.razorpay_mock(order_id="order_DOOMED")
        order = self.create_order()
        flaky_save, calls = self._flaky_save(fail_times=99)

        with mock.patch.object(Order, "save", flaky_save):
            with self.assertRaises(IntegrityError):
                self.client.post(
                    "/api/v1/store/orders/payment/",
                    {"order_id": order.id},
                    format="json",
                )

        order.refresh_from_db()
        self.assertIsNone(order.razorpay_order_id)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).count(),
            0,
        )

    def test_persist_race_adopts_the_committed_winner(self):
        client_mock = self.razorpay_mock(order_id="order_LOSER")
        order = self.create_order()
        winner = Order.objects.get(pk=order.pk)
        winner.razorpay_order_id = "order_WINNER"

        locked = mock.MagicMock()
        locked.get.return_value = winner
        with mock.patch.object(Order.objects, "select_for_update", return_value=locked):
            res = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["razorpay_order_id"], "order_WINNER")
        # The mint moved under the row lock (#111 C2): the locked re-check
        # adopts the winner before any gateway call, so the loser mints
        # nothing instead of minting an orphan to discard.
        client_mock.order.create.assert_not_called()
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).count(),
            0,
        )


@tag("orders")
class VerifyPaymentTests(OrderTestBase):
    def _prepare_paid_setup(
        self, coupon=None, order_id="order_TEST001", payment_id="pay_TEST001"
    ):
        client_mock = self.razorpay_mock(order_id=order_id)
        order = self.create_order(coupon=coupon)
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": "sig",
        }
        return client_mock, order, payload

    def test_deadlock_exhaustion_answers_503_with_retry_after(self):
        _client_mock, order, payload = self._prepare_paid_setup()
        attempts = []

        def always_deadlocked(locked_order, **kwargs):
            attempts.append(locked_order.pk)
            raise OperationalError("deadlock detected (40P01)")

        with mock.patch.object(
            payment_views, "commit_order_sale", side_effect=always_deadlocked
        ):
            with self.assertLogs("orders.inventory", level="ERROR") as logs:
                res = self.client.post(
                    "/api/v1/store/orders/payment/verify/", payload, format="json"
                )
        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(res.headers.get("Retry-After"), "1")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(any("exhausted" in line for line in logs.output))
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_forged_signature_rejected_400(self):
        client_mock, order, payload = self._prepare_paid_setup()
        self.razorpay_fail_signature(client_mock)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment verification failed")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_failed_verify_marks_payment_failed_and_stays_retryable(self):
        client_mock, order, payload = self._prepare_paid_setup()
        self.razorpay_fail_signature(client_mock)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "failed")
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_retry_after_failure_captures_normally(self):
        client_mock, order, payload = self._prepare_paid_setup()
        self.razorpay_fail_signature(client_mock)
        first = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(first.status_code, 400, first.data)
        self.product.refresh_from_db()

        self.razorpay_mock(order_id=order.razorpay_order_id)
        second = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(second.status_code, 200, second.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST001")
        self.assertIsNotNone(order.paid_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)

    def test_failed_verify_marks_nothing_without_a_matching_order(self):
        client_mock, order, payload = self._prepare_paid_setup()
        self.razorpay_fail_signature(client_mock)

        forged = dict(payload, razorpay_order_id="order_NOTYOURS")
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", forged, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment verification failed")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(
            order.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )

    def test_failed_verify_writes_nothing_on_an_already_processed_order(self):
        client_mock, order, payload = self._prepare_paid_setup()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        ok = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(ok.status_code, 200, ok.data)

        self.razorpay_fail_signature(client_mock)
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_verify_requires_all_payment_fields(self):
        self.razorpay_mock()
        full = {
            "razorpay_order_id": "order_X",
            "razorpay_payment_id": "pay_X",
            "razorpay_signature": "sig",
        }
        for missing in (
            "razorpay_order_id",
            "razorpay_payment_id",
            "razorpay_signature",
        ):
            with self.subTest(missing=missing):
                payload = {k: v for k, v in full.items() if k != missing}
                res = self.client.post(
                    "/api/v1/store/orders/payment/verify/", payload, format="json"
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], "Payment details are required")

    def test_verified_payment_updates_stock_coupon_cart_and_status(self):
        second = self.make_product(name="Oud Royale", price="250.00", stock=4)
        self.seed_session_cart([])
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=second, quantity=1)
        coupon = self.make_coupon(code="PCT10", discount_value="10", usage_limit=5)
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_PAYOK")

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_OK123",
            "razorpay_signature": "sig",
        }
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        self.assertEqual(res.data["razorpay_payment_id"], "pay_OK123")

        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.razorpay_payment_id, "pay_OK123")

        self.product.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertEqual(second.variants.get().stock, 3)

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

        cart_items = list(CartItem.objects.filter(cart=cart))
        self.assertEqual(cart_items, [])

    def test_verify_sweeps_a_legacy_session_cart_with_no_order_link(self):
        """Orders minted before Cart.order existed have no link, so the browser verify's own session sweep is the only clear those legacy rows get."""
        self.auth(None)
        legacy = Cart.objects.create(session_id=self.client.session.session_key)
        CartItem.objects.create(cart=legacy, product=self.product, quantity=2)
        self.auth(self.token)

        _client_mock, order, payload = self._prepare_paid_setup()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(legacy.items.count(), 0)

    def test_verify_succeeds_when_the_session_has_no_cart_row(self):
        """The legacy sweep is best-effort: a browser with a session cookie but no cart row must not turn a successful capture into an error."""
        self.auth(None)
        # A session cookie with no cart row behind it.
        self.assertTrue(self.client.session.session_key)
        self.auth(self.token)

        _client_mock, order, payload = self._prepare_paid_setup()
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_verified_payment_writes_one_sale_movement_per_product(self):
        second = self.make_product(name="Oud Royale", price="250.00", stock=4)
        cart = self.current_cart()
        CartItem.objects.create(cart=cart, product=second, quantity=1)
        order = self.create_order()
        self.razorpay_mock(order_id="order_LEDGER")
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        order.refresh_from_db()
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_LEDGER",
            "razorpay_signature": "sig",
        }

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        movements = list(StockMovement.objects.order_by("product_id"))
        self.assertEqual(len(movements), 2)

        first, second_move = movements
        self.assertEqual(first.product_id, self.product.id)
        self.assertEqual(first.delta, -2)
        self.assertEqual(first.reason, StockMovement.Reason.SALE)
        self.assertEqual(first.stock_after, 8)
        self.assertIsNone(first.created_by)
        self.assertEqual(first.note, f"Order #{order.id}")

        self.assertEqual(second_move.product_id, second.id)
        self.assertEqual(second_move.delta, -1)
        self.assertEqual(second_move.reason, StockMovement.Reason.SALE)
        self.assertEqual(second_move.stock_after, 3)
        self.assertIsNone(second_move.created_by)
        self.assertEqual(second_move.note, f"Order #{order.id}")

        self.product.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertEqual(second.variants.get().stock, 3)

    def test_verify_without_session_cookie_clears_the_linked_cart(self):
        """Cart cleanup follows the Cart.order link inside commit_order_sale, so it no longer depends on the request carrying the session cookie."""
        coupon = self.make_coupon(code="PCT10", discount_value="10")
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_NOPAY")

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        order.refresh_from_db()
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_OK",
            "razorpay_signature": "sig",
        }
        no_cookie = self.fresh_client()
        no_cookie.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        with self.captureOnCommitCallbacks(execute=True):
            res = no_cookie.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            CartItem.objects.count(), 0
        )  # cleared via the order link, not the (absent) cookie

    def test_second_verify_rejected_idempotent(self):
        coupon = self.make_coupon(code="PCT10", discount_value="10", usage_limit=5)
        _, order, payload = self._prepare_paid_setup(coupon=coupon)
        first = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(first.status_code, 200, first.data)

        second = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(second.data["error"], "This order has already been processed")

        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_insufficient_stock_at_verify_returns_409(self):
        """V-03, as updated by #86: stock gone at verify binds the captured
        money held-for-refund (pending order, captured payment), where the
        pre-#86 pin left it pending and unbound to hide the charge."""
        order = self.create_order()
        self.razorpay_mock(order_id="order_RACE")
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        order.refresh_from_db()
        Product.objects.filter(pk=self.product.pk).update(
            stock=1
        )  # sold out elsewhere meanwhile
        self.product.variants.update(stock=1)

        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_RACE",
            "razorpay_signature": "sig",
        }
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["error"],
            "An item is no longer available in the requested quantity",
        )
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(self.product.stock, 1)
        # #86: the confirmed capture binds held instead of vanishing unbound.
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RACE")
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_coupon_invalidated_between_checkout_and_verify_returns_409(self):
        coupon = self.make_coupon(code="PCT10", discount_value="10", usage_limit=1)
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_CP")
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        Coupon.objects.filter(pk=coupon.pk).update(used_count=1)
        order.refresh_from_db()

        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_CP",
            "razorpay_signature": "sig",
        }
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_commit_time_coupon_limit_refusal_returns_409(self):
        """Defence in depth: if the sale writer refuses a coupon that the
        pre-check just passed, the callback answers the same 409 rather than
        surfacing a 500."""
        coupon = self.make_coupon(code="RACED", discount_value="10", usage_limit=1)
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_RACED")
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        order.refresh_from_db()

        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_RACED",
            "razorpay_signature": "sig",
        }
        with mock.patch.object(
            payment_views,
            "commit_order_sale",
            side_effect=CouponUsageExceeded(coupon.pk, 1, 1),
        ):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        # #86: a refused capture after provider confirmation binds held.
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RACED")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )

    def test_verify_rejects_mismatched_razorpay_order_id(self):
        _, order, payload = self._prepare_paid_setup()
        payload["razorpay_order_id"] = "order_SOMEONE_ELSE"

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not belong to this order")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    def test_a_legacy_intent_in_a_non_two_decimal_currency_is_refused(self):
        # A pre-marker intent was minted at the 2-dp x100 scale: for this JPY
        # order that is 100000 minor units, not the exponent-correct 1000.
        # Verify reconstructs the legacy scale (never converts it) and refuses.
        order = self.create_order()
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_id="order_LEGACY"
        )
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_LEGACY",
                "razorpay_payment_id": "pay_LEGACY",
                "razorpay_signature": "sig",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment amount does not match this order")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)

    def test_verify_requires_order_id_and_known_order(self):
        self.razorpay_mock()
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "razorpay_order_id": "order_X",
                "razorpay_payment_id": "pay_X",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "order_id is required")

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": 999999,
                "razorpay_order_id": "order_X",
                "razorpay_payment_id": "pay_X",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Order not found")

    def test_verify_scoped_to_owner(self):
        other = self.make_user("seller")
        other_order = Order.objects.create(
            user=other,
            full_name="S",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )
        self.razorpay_mock(order_id="order_THEIRS")
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": other_order.id,
                "razorpay_order_id": "order_THEIRS",
                "razorpay_payment_id": "pay_THEIRS",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)

    def test_confirmation_is_enqueued_not_sent_inline(self):
        """verify_payment writes a NotificationOutbox row inside its money block; it never calls the send paths or opens SMTP on the request thread."""
        client_mock, order, payload = self._prepare_paid_setup()

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            with mock.patch.object(notifications, "dispatch") as sync_dispatch:
                with mock.patch.object(
                    notifications, "dispatch_on_commit"
                ) as post_commit_dispatch:
                    res = self.client.post(
                        "/api/v1/store/orders/payment/verify/", payload, format="json"
                    )

        self.assertEqual(res.status_code, 200, res.data)
        enqueue_mock.assert_called_once_with(
            AuditEvent.EventType.ORDER_PAID, {"order": order}
        )
        sync_dispatch.assert_not_called()
        post_commit_dispatch.assert_not_called()

    def test_verify_payment_contains_a_real_database_error_from_the_outbox_check(self):
        """PR271-delta2: a real DatabaseError in the outbox check aborts the capture.

        The check SELECT is the only statement enqueue_durable runs outside a
        savepoint, so on PostgreSQL its failure poisons the caller's money
        transaction: the view still answers 200 while the capture rolls back.
        The pin asserts the money row (not the status code) and that the
        intent recorded the failure for replay.
        """
        client_mock, order, payload = self._prepare_paid_setup()
        real_check = notifications._intent_enqueued

        def aborting_check(intent):
            # A real server error, not a mock exception: bigint overflow is a
            # PG DataError / SQLite OperationalError, and PG refuses every
            # later statement until the enclosing transaction is rolled back.
            with connection.cursor() as cursor:
                cursor.execute("SELECT abs(-9223372036854775808)")
            return real_check(intent)

        try:
            with transaction.atomic():
                with mock.patch.object(
                    notifications, "_intent_enqueued", aborting_check
                ):
                    res = self.client.post(
                        "/api/v1/store/orders/payment/verify/", payload, format="json"
                    )
        except DatabaseError:
            res = None

        # A 200 over a rolled-back capture is exactly the bug, so the order
        # row is asserted first and the response only afterwards.
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, payload["razorpay_payment_id"])
        self.assertIsNotNone(res)
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        intent = NotificationIntent.objects.get(
            event_type=AuditEvent.EventType.ORDER_PAID
        )
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertRegex(intent.last_error, r"^(DataError|OperationalError): ")
        self.assertEqual(intent.attempts, 1)
        # The failed attempt's outbox write rolled back with it; replay is
        # what delivers the mail, exactly once.
        self.assertFalse(
            NotificationOutbox.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).exists()
        )
        self.assertEqual(
            notifications.replay_pending_notification_intents().delivered, 1
        )
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(
            NotificationOutbox.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )

    def test_no_mail_is_sent_on_the_request_thread_and_the_queue_delivers(self):
        client_mock, order, payload = self._prepare_paid_setup()
        mail.outbox.clear()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        # Nothing sent on the request thread; the intent is queued instead.
        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get(event_type=AuditEvent.EventType.ORDER_PAID)
        self.assertEqual(row.status, NotificationOutbox.Status.PENDING)
        self.assertEqual(
            row.payload, {"order": {"label": "orders.order", "pk": order.pk}}
        )
        with self.assertLogs("common.notifications", level="INFO"):
            notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [order.user.email])
        # PR #148: confirmation subject carries order_number, never the pk.
        self.assertIn(order.order_number, mail.outbox[0].subject)
        self.assertNotIn(f"#{order.id}", mail.outbox[0].subject)
        row.refresh_from_db()
        self.assertEqual(row.status, NotificationOutbox.Status.SENT)

    def test_enqueue_failure_never_breaks_the_captured_payment(self):
        """Notification outage isolation: an outbox write that raises leaves the captured payment confirmed and the response 200."""
        client_mock, order, payload = self._prepare_paid_setup()

        with mock.patch.object(
            notifications,
            "enqueue",
            side_effect=RuntimeError("outbox unavailable"),
        ):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(NotificationOutbox.objects.count(), 0)


@tag("orders")
class CheckoutCouponValidationTests(OrderTestBase):
    """The checkout path re-validates the coupon server-side (never trust the preview), so every rejection branch must be reachable here too."""

    def test_checkout_coupon_rejections(self):
        cases = [
            ("unknown", "GHOST404", "Invalid coupon code"),
            (
                "inactive",
                self.make_coupon(code="DEAD", active=False).code,
                "This coupon is inactive",
            ),
            (
                "expired",
                self.make_coupon(
                    code="OLD", valid_until=timezone.now() - timedelta(minutes=1)
                ).code,
                "This coupon has expired",
            ),
            (
                "not-yet-valid",
                self.make_coupon(
                    code="FUTURE", valid_from=timezone.now() + timedelta(days=1)
                ).code,
                "This coupon is not active yet",
            ),
            (
                "usage-limit",
                self.make_coupon(code="MAXED", usage_limit=5, used_count=5).code,
                "This coupon has reached its usage limit",
            ),
            (
                "min-order",
                self.make_coupon(code="BIGSPEND", minimum_order_amount="5000").code,
                "Minimum order amount is required",
            ),
        ]
        for name, code, expected_error in cases:
            with self.subTest(case=name):
                res = self.checkout(coupon_code=code)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected_error)
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_percentage_cap_reaches_persisted_totals(self):
        self.make_coupon(code="HALFCAP", discount_value="50", maximum_discount="300")
        res = self.checkout(coupon_code="HALFCAP")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get()
        self.assertEqual(order.discount_amount, Decimal("300.00"))
        self.assertEqual(order.total_amount, Decimal("700.00"))

    def test_checkout_fixed_clamp_reaches_persisted_totals(self):
        self.make_coupon(code="FLAT1500", discount_type="fixed", discount_value="1500")
        res = self.checkout(coupon_code="FLAT1500")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get()
        self.assertEqual(order.discount_amount, Decimal("1000.00"))
        self.assertEqual(order.total_amount, Decimal("0.00"))


@tag("orders")
class CheckoutCartLookupTests(OrderTestBase):
    def test_checkout_with_session_but_no_cart_row_404(self):
        Cart.objects.all().delete()
        res = self.checkout()
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Cart not found")

    def test_apply_coupon_with_session_but_no_cart_row_404(self):
        self.make_coupon(code="SAVE10", discount_value="10")
        Cart.objects.all().delete()
        res = self.client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "SAVE10"}, format="json"
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Cart not found")


@tag("orders")
class OrderListTests(OrderTestBase):
    def test_order_list_requires_authentication(self):
        res = self.fresh_client().get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 401, res.data)

    def test_order_list_scoped_to_owner(self):
        other = self.make_user("seller")
        coupon = self.make_coupon(code="PCT10", discount_value="10")
        mine = self.create_order(coupon=coupon)
        theirs = Order.objects.create(
            user=other,
            full_name="S",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )

        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 200, res.data)
        ids = [row["id"] for row in res.data["results"]]
        self.assertEqual(ids, [mine.id])
        self.assertNotIn(theirs.id, ids)
        self.assertEqual(res.data["results"][0]["coupon"], "PCT10")
        self.assertEqual(res.data["results"][0]["items"][0]["price"], "500.00")

    def test_model_string_representations(self):
        order = self.create_order()
        item = order.items.first()
        self.assertEqual(str(order), f"Order #{order.id} - buyer")
        self.assertEqual(str(item), "Rose Aurum x 2")


@tag("orders")
class OrderDetailTests(OrderTestBase):
    """Ownership is part of the lookup, so a foreign order is a uniform 404 -- never a 200 (the IDOR pin) and never a 403 that would confirm existence."""

    def test_owner_gets_own_order_detail(self):
        order = self.create_order()
        res = self.client.get(f"/api/v1/store/orders/{order.id}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], order.id)
        self.assertEqual(res.data["order_number"], order.order_number)
        self.assertEqual(res.data["status"], "pending")
        self.assertEqual(res.data["total_amount"], "1000.00")
        self.assertEqual(res.data["items"][0]["product_name"], "Rose Aurum")

    def test_other_users_order_is_404_not_200(self):
        mine = self.create_order()
        self.make_user("intruder")
        intruder = self.fresh_client()
        self.api_login("intruder", client=intruder)
        res = intruder.get(f"/api/v1/store/orders/{mine.id}/")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Order not found")

    def test_unknown_order_id_is_404(self):
        res = self.client.get("/api/v1/store/orders/999999/")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Order not found")

    def test_order_detail_requires_authentication(self):
        order = self.create_order()
        res = self.fresh_client().get(f"/api/v1/store/orders/{order.id}/")
        self.assertEqual(res.status_code, 401, res.data)

    def test_order_detail_served_on_the_v1_mirror(self):
        order = self.create_order()
        res = self.client.get(f"/api/v1/store/orders/{order.id}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], order.id)


@tag("orders")
class OrderHistoryPaginationTests(OrderTestBase):
    """The spec pins neither page size nor envelope here, so the house page-number envelope (products-listing parity, the shape the frontend builds to) is used with env-driven defaults."""

    def _checkout_distinct_orders(self, count):
        # Distinct shipping payloads so the dedup guard treats each checkout as a deliberate new
        # purchase, not a replay.
        for i in range(count):
            res = self.checkout(city=f"City {i}")
            self.assertEqual(res.status_code, 201, res.data)

    def test_history_envelope_shape_and_default_page(self):
        self._checkout_distinct_orders(3)
        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            set(res.data.keys()),
            {
                "count",
                "total_pages",
                "current_page",
                "next_page",
                "previous_page",
                "results",
            },
        )
        self.assertEqual(res.data["count"], 3)
        self.assertEqual(res.data["total_pages"], 1)
        self.assertEqual(res.data["current_page"], 1)
        self.assertFalse(res.data["next_page"])
        self.assertFalse(res.data["previous_page"])
        self.assertEqual(len(res.data["results"]), 3)

    def test_history_is_newest_first_and_page_param_selects(self):
        older = self.create_order()
        res = self.checkout(city="Pune")
        newer = Order.objects.get(id=res.data["id"])

        with override_settings(ORDER_HISTORY_PAGE_SIZE=1):
            page1 = self.client.get("/api/v1/store/orders/")
            self.assertEqual(page1.data["total_pages"], 2)
            self.assertEqual([row["id"] for row in page1.data["results"]], [newer.id])
            self.assertTrue(page1.data["next_page"])
            self.assertFalse(page1.data["previous_page"])

            page2 = self.client.get("/api/v1/store/orders/?page=2")
            self.assertEqual([row["id"] for row in page2.data["results"]], [older.id])
            self.assertTrue(page2.data["previous_page"])
            self.assertFalse(page2.data["next_page"])

    def test_page_size_param_overrides_default(self):
        self._checkout_distinct_orders(3)
        res = self.client.get("/api/v1/store/orders/?page_size=2")
        self.assertEqual(len(res.data["results"]), 2)
        self.assertEqual(res.data["total_pages"], 2)
        self.assertEqual(res.data["current_page"], 1)

    def test_page_size_is_capped(self):
        self._checkout_distinct_orders(3)
        with override_settings(ORDER_HISTORY_MAX_PAGE_SIZE=2):
            res = self.client.get("/api/v1/store/orders/?page_size=1000")
        self.assertEqual(len(res.data["results"]), 2)

    def test_invalid_page_size_falls_back_to_default(self):
        self._checkout_distinct_orders(2)
        for raw in ("abc", "0", "-5"):
            with self.subTest(page_size=raw):
                res = self.client.get(f"/api/v1/store/orders/?page_size={raw}")
                self.assertEqual(len(res.data["results"]), 2)

    def test_invalid_page_number_falls_back_to_first_page(self):
        self._checkout_distinct_orders(2)
        res = self.client.get("/api/v1/store/orders/?page=not-a-page")
        self.assertEqual(res.data["current_page"], 1)
        self.assertEqual(len(res.data["results"]), 2)

    def test_empty_history_is_a_valid_first_page(self):
        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.data["count"], 0)
        self.assertEqual(res.data["total_pages"], 1)
        self.assertEqual(res.data["results"], [])


@tag("orders")
class BusinessEventTimestampTests(OrderTestBase):
    """One named column per business event, NULL until it happens, written once by the code path that performs it; updated_at is never overloaded to stand for an event."""

    BUSINESS_FIELDS = (
        "paid_at",
        "fulfilled_at",
        "shipped_at",
        "delivered_at",
        "cancelled_at",
        "refunded_at",
    )

    def _verify_payload(self, order):
        return {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_TS001",
            "razorpay_signature": "sig",
        }

    def _admin_client(self):
        """Superuser session on a fresh client: logging in on the API client would swap the session and drop the buyer's cart under the order being created."""
        if not User.objects.filter(username="tsboss").exists():
            User.objects.create_superuser(
                "tsboss", "tsboss@example.com", "S3cure-Passphrase!"
            )
        admin_client = self.fresh_client()
        self.assertTrue(
            admin_client.login(username="tsboss", password="S3cure-Passphrase!")
        )
        return admin_client

    def _run_admin_action(self, action, orders):
        admin_client = self._admin_client()
        return admin_client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def _admin_login(self):
        if not User.objects.filter(username="tsboss").exists():
            User.objects.create_superuser(
                "tsboss", "tsboss@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username="tsboss", password="S3cure-Passphrase!")
        )

    def test_new_order_starts_with_all_business_timestamps_null(self):
        order = self.create_order()
        for field in self.BUSINESS_FIELDS:
            with self.subTest(field=field):
                self.assertIsNone(getattr(order, field))

    def test_verify_writes_paid_at_once_and_replay_never_overwrites(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_TS")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()

        first = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(first.status_code, 200, first.data)
        order.refresh_from_db()
        self.assertIsNotNone(order.paid_at)
        self.assertGreaterEqual(order.paid_at, order.created_at)
        first_paid_at = order.paid_at

        # The already-processed gate rejects the replay, and paid_at must keep the exact first value --
        # a re-verify never re-stamps the event.
        replay = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(replay.status_code, 400, replay.data)
        order.refresh_from_db()
        self.assertEqual(order.paid_at, first_paid_at)

    def test_failed_verify_leaves_paid_at_null(self):
        order = self.create_order()
        client_mock = self.razorpay_mock(order_id="order_TSFAIL")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.razorpay_fail_signature(client_mock)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )

        self.assertEqual(res.status_code, 400, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.paid_at)

    def test_admin_cancel_bulk_stamps_cancelled_at_once(self):
        order = self.create_order()

        res = self._run_admin_action("cancel_pending", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertIsNotNone(order.cancelled_at)
        # Cancelling stamps exactly one event: a cancelled order was never paid, shipped or refunded.
        self.assertIsNone(order.paid_at)
        self.assertIsNone(order.fulfilled_at)
        self.assertIsNone(order.shipped_at)
        self.assertIsNone(order.delivered_at)
        self.assertIsNone(order.refunded_at)

        # The pending filter skips already-cancelled rows, so a re-run never mutates the stamp.
        first_cancelled_at = order.cancelled_at
        res = self._run_admin_action("cancel_pending", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.cancelled_at, first_cancelled_at)

    def test_admin_bulk_cancel_spares_a_pending_order_with_a_held_capture(self):
        # task: T-20261210-006 — pending-plus-captured is held money, not an
        # unpaid order, so the bulk unpaid-cancel must skip it under the
        # lock and leave it for the refund seam.
        order = self.create_order()
        order.payment_status = "captured"
        order.razorpay_payment_id = "pay_HELD_BULK"
        order.paid_at = timezone.now()
        order.save(update_fields=["payment_status", "razorpay_payment_id", "paid_at"])

        res = self._run_admin_action("cancel_pending", [order])

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)
        self.assertIsNotNone(order.paid_at)

    def test_admin_change_form_cancel_spares_a_pending_order_with_a_held_capture(self):
        # task: T-20261210-006 — the change form is a third staff door to
        # the same cancellation; it must refuse the pending-plus-captured
        # move exactly like the API and bulk doors.
        self._admin_login()
        order = self.create_order()
        order.payment_status = "captured"
        order.razorpay_payment_id = "pay_HELD_FORM"
        order.paid_at = timezone.now()
        order.save(update_fields=["payment_status", "razorpay_payment_id", "paid_at"])
        res = self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "cancelled",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("captured payment is held", res.content.decode().lower())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)

        # A confirmed order keeps the machine's own refusal on this door:
        # the held guard answers only the pending shape.
        confirmed = Order.objects.create(
            user=self.buyer,
            full_name="TS Buyer",
            phone="9876543210",
            address="1 Timeline Way",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            razorpay_payment_id="pay_CONFIRMED_FORM",
            total_amount=Decimal("10.00"),
        )
        res = self.client.post(
            f"/admin/orders/order/{confirmed.id}/change/",
            {
                "user": confirmed.user_id,
                "full_name": confirmed.full_name,
                "phone": confirmed.phone,
                "address": confirmed.address,
                "city": confirmed.city,
                "state": confirmed.state,
                "pincode": confirmed.pincode,
                "status": "cancelled",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("cannot move from", res.content.decode().lower())
        self.assertNotIn("captured payment is held", res.content.decode().lower())
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, "confirmed")

    def test_cancel_confirmation_does_not_promise_cancelling_a_held_capture(self):
        # task: T-20261210-006 — the bulk confirmation summary is part of
        # the bulk door: a pending-plus-captured row must be reported as
        # skipped for refund, never as about to be cancelled unpaid.
        from django.contrib.admin.sites import AdminSite

        def bare(status, payment_status, total):
            return Order.objects.create(
                user=self.buyer,
                full_name="Held Buyer",
                phone="9876543210",
                address="1 Queue Lane",
                city="Mumbai",
                state="Maharashtra",
                pincode="400001",
                status=status,
                payment_status=payment_status,
                total_amount=Decimal(total),
            )

        unpaid = bare("pending", "pending", "100.00")
        held = bare("pending", "captured", "200.00")
        paid = bare("confirmed", "captured", "300.00")
        cancelled = bare("cancelled", "pending", "400.00")

        details = OrderAdmin(Order, AdminSite()).confirmation_details(
            None, "cancel_pending", [unpaid, held, paid, cancelled]
        )

        self.assertEqual(
            details["summary"],
            f"1 of 4 selected order(s) will be cancelled, totalling 100.00 "
            f"{unpaid.currency}",
        )
        self.assertEqual(
            [row["fields"][2] for row in details["rows"]],
            [
                ("Resulting state", "pending → cancelled"),
                (
                    "Resulting state",
                    "pending → unchanged (captured payment held — refund it, "
                    "never cancelled here)",
                ),
                (
                    "Resulting state",
                    "confirmed → unchanged (paid, never cancelled here)",
                ),
                ("Resulting state", "cancelled → unchanged (already cancelled)"),
            ],
        )

    def test_admin_change_form_cancel_stamps_cancelled_at(self):
        self._admin_login()
        order = Order.objects.create(
            user=self.buyer,
            full_name="TS Buyer",
            phone="9876543210",
            address="1 Timeline Way",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        res = self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "cancelled",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertIsNotNone(order.cancelled_at)

    def test_business_timestamps_exposed_read_only_everywhere(self):
        order = self.create_order()

        for field in self.BUSINESS_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, OrderSerializer.Meta.fields)
                self.assertIn(field, OrderSerializer.Meta.read_only_fields)
                self.assertIn(field, OrderAdmin.readonly_fields)
                self.assertIn(field, dict(OrderAdmin.fieldsets)["Timestamps"]["fields"])

        self.assertIn("paid_at", OrderAdmin.list_display)
        self.assertIn("cancelled_at", OrderAdmin.list_display)

        listing = self.client.get("/api/v1/store/orders/")
        self.assertEqual(listing.status_code, 200, listing.data)
        row = listing.data["results"][0]
        self.assertEqual(row["id"], order.id)
        for field in self.BUSINESS_FIELDS:
            self.assertIsNone(row[field])


@tag("orders")
class OrderIndexSchemaTests(ApiTestCase):
    """The prescribed composites land as explicit Meta.indexes; the order-number and payment-provider prescriptions stay satisfied by their UNIQUE constraints, which already imply an index."""

    def _order_constraints(self):
        with connection.cursor() as cursor:
            return connection.introspection.get_constraints(
                cursor, Order._meta.db_table
            )

    def _explicit_index_columns(self):
        return [
            info["columns"]
            for info in self._order_constraints().values()
            if info["index"]
        ]

    def test_meta_declares_exactly_the_spec_starting_composites(self):
        """Later indexes must come from measured query patterns, i.e. a conscious edit to this set, never silent accretion."""
        declared = {tuple(index.fields) for index in Order._meta.indexes}
        self.assertEqual(
            declared,
            {
                ("user", "-created_at"),
                ("status", "created_at"),
                ("-created_at", "-id"),
            },
        )

    def test_customer_and_creation_date_composite_exists_at_db_level(self):
        matching = [
            columns
            for columns in self._explicit_index_columns()
            if columns == ["user_id", "created_at"]
        ]
        self.assertTrue(matching, "no (user_id, created_at) index on orders_order")

    def test_status_and_creation_date_composite_exists_at_db_level(self):
        matching = [
            columns
            for columns in self._explicit_index_columns()
            if columns == ["status", "created_at"]
        ]
        self.assertTrue(matching, "no (status, created_at) index on orders_order")

    def test_order_number_stays_satisfied_by_its_unique_constraint(self):
        """2555: order_number's UNIQUE constraint already provides the lookup index (and the IntegrityError authority), so no duplicate explicit index is stacked on top."""
        covering = covering_indexes(Order, "order_number")
        self.assertTrue(covering, "no constraint on order_number at all")
        self.assertTrue(
            any(info["unique"] for info in covering.values()),
            f"order_number has no unique covering constraint: {covering}",
        )
        self.assertEqual(
            redundant_covering_indexes(Order, "order_number"),
            {},
            "order_number grew a non-unique duplicate index",
        )

    def test_payment_provider_references_stay_constraint_covered(self):
        """2559: the provider references live on Order, each unique=True, whose backing unique indexes are the prescribed starting indexes."""
        for column in ("razorpay_order_id", "razorpay_payment_id"):
            with self.subTest(column=column):
                covering = covering_indexes(Order, column)
                self.assertTrue(covering, f"no constraint on {column}")
                self.assertTrue(
                    any(info["unique"] for info in covering.values()),
                    f"{column} has no unique covering constraint: {covering}",
                )
                self.assertEqual(
                    redundant_covering_indexes(Order, column),
                    {},
                    f"{column} grew a non-unique duplicate index",
                )


@tag("orders")
class AdminOrdersApiTests(ApiTestCase):
    LIST_URL = "/api/v1/admin/orders/"
    V1_LIST_URL = "/api/v1/admin/orders/"

    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.order = self._make_order(self.buyer)

    @staticmethod
    def _make_order(user, status="pending", **overrides):
        fields = {
            "user": user,
            "full_name": "Seam Buyer",
            "phone": "9999999999",
            "address": "1 Test Lane",
            "city": "Indore",
            "state": "MP",
            "pincode": "452001",
            "total_amount": Decimal("750.00"),
        }
        fields.update(overrides)
        fields.setdefault("status", status)
        order = Order.objects.create(**fields)
        return order

    @staticmethod
    def _user_with_role(username, role):
        from django.contrib.auth.models import Group

        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def test_anonymous_list_is_403_in_the_uniform_envelope(self):
        res = self.client.get(self.LIST_URL)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(
            res.data["error"], "You do not have permission to perform this action."
        )
        self.assertEqual(res.data["code"], "permission_denied")
        self.assertIn("details", res.data)

    def test_customer_without_staff_role_is_403_on_list(self):
        self.client.force_authenticate(self.buyer)
        res = self.client.get(self.LIST_URL)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "permission_denied")

    def test_finance_role_reads_every_order_unscoped(self):
        other_buyer = self.make_user("other_buyer")
        self._make_order(other_buyer)
        finance = self._user_with_role("finmgr", ROLE_FINANCE)
        self.client.force_authenticate(finance)
        res = self.client.get(self.LIST_URL)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 2)

    def test_detail_anonymous_and_unprivileged_are_403(self):
        for client_user in (None, self.buyer):
            client = self.fresh_client()
            if client_user is not None:
                client.force_authenticate(client_user)
            res = client.get(f"{self.LIST_URL}{self.order.id}/")
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.data["code"], "permission_denied")

    def test_finance_role_reads_detail(self):
        finance = self._user_with_role("finmgr", ROLE_FINANCE)
        self.client.force_authenticate(finance)
        res = self.client.get(f"{self.LIST_URL}{self.order.id}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], self.order.id)
        self.assertEqual(res.data["order_number"], self.order.order_number)
        self.assertEqual(res.data["status"], "pending")

    def test_write_endpoints_deny_orders_read_only_role(self):
        from django.contrib.admin.models import LogEntry

        finance = self._user_with_role("finmgr", ROLE_FINANCE)
        self.client.force_authenticate(finance)
        for path in (
            f"{self.LIST_URL}{self.order.id}/fulfill/",
            f"{self.LIST_URL}{self.order.id}/cancel/",
        ):
            res = self.client.post(path)
            self.assertEqual(res.status_code, 403, res.data)
            self.assertEqual(res.data["code"], "permission_denied")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_list_uses_the_house_page_number_envelope(self):
        admin = self.make_staff()
        self.client.force_authenticate(admin)
        for _ in range(3):
            self._make_order(self.buyer)
        res = self.client.get(self.LIST_URL)
        self.assertEqual(res.status_code, 200, res.data)
        for key in ("count", "total_pages", "current_page", "results"):
            self.assertIn(key, res.data)
        self.assertEqual(res.data["count"], 4)
        self.assertEqual(len(res.data["results"]), 4)

    def test_detail_unknown_id_is_uniform_404(self):
        admin = self.make_staff()
        self.client.force_authenticate(admin)
        res = self.client.get(f"{self.LIST_URL}999999/")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.data["error"], "Order not found")
        self.assertEqual(res.data["code"], "not_found")

    def test_list_and_detail_served_on_v1_admin_mirror(self):
        admin = self.make_staff()
        self.client.force_authenticate(admin)
        res = self.client.get(self.V1_LIST_URL)
        self.assertEqual(res.status_code, 200, res.data)
        res = self.client.get(f"{self.V1_LIST_URL}{self.order.id}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], self.order.id)

    def test_fulfill_advances_pending_to_confirmed_and_audits(self):
        from django.contrib.admin.models import CHANGE, LogEntry

        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}{self.order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")
        entry = LogEntry.objects.get(object_id=str(self.order.id))
        self.assertEqual(entry.user, support)
        self.assertEqual(entry.action_flag, CHANGE)
        self.assertIn("Fulfilled via API", entry.change_message)

    def test_fulfill_walks_one_step_per_call(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        # The shipped step requires the row a real checkout leaves behind -- items plus a captured
        # payment.
        walk_product = self.make_product(
            name="Walk Rose", price="750.00", stock=5, category="Floral"
        )
        _attach_order_item(self.order, walk_product)
        # PR162-delta1: pending+captured is the held shape, so the capture
        # lands after the confirm step, as the sale writers leave it.
        for expected in ("confirmed", "shipped", "delivered"):
            if expected == "shipped":
                self.order.payment_status = "captured"
                self.order.save(update_fields=["payment_status"])
            res = self.client.post(f"{self.LIST_URL}{self.order.id}/fulfill/")
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["status"], expected)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_fulfill_rejects_terminal_states_in_the_envelope(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        for status_value in ("delivered", "cancelled"):
            order = self._make_order(self.buyer, status=status_value)
            res = self.client.post(f"{self.LIST_URL}{order.id}/fulfill/")
            self.assertEqual(res.status_code, 409, res.data)
            self.assertEqual(res.data["code"], "conflict")
            self.assertIn(status_value, res.data["error"])
            self.assertIn("allowed", res.data["details"])
            order.refresh_from_db()
            self.assertEqual(order.status, status_value)

    def test_fulfill_unknown_order_is_404(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}999999/fulfill/")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.data["code"], "not_found")

    def test_fulfill_served_on_v1_admin_mirror(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.V1_LIST_URL}{self.order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")

    def test_cancel_marks_pending_cancelled_and_stamps_cancelled_at(self):
        from django.contrib.admin.models import CHANGE, LogEntry

        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "cancelled")
        self.assertIsNotNone(self.order.cancelled_at)
        entry = LogEntry.objects.get(object_id=str(self.order.id))
        self.assertEqual(entry.action_flag, CHANGE)
        self.assertIn("Cancelled via API", entry.change_message)

    def test_cancel_rejects_paid_order_with_refund_hint(self):
        paid = self._make_order(self.buyer, status="confirmed")
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}{paid.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["code"], "conflict")
        self.assertIn("refund", res.data["error"])
        # #79 PR4: the hint names the canonical v1 admin refund endpoint.
        self.assertIn("POST /api/v1/admin/orders/<id>/refund/", res.data["error"])
        self.assertNotIn("/api/admin/orders/", res.data["error"])
        paid.refresh_from_db()
        self.assertEqual(paid.status, "confirmed")
        self.assertIsNone(paid.cancelled_at)

    def test_cancel_rejects_a_pending_order_with_a_held_capture(self):
        # task: T-20261210-006 — a coupon-refused capture leaves the order
        # pending with captured money; the unpaid-cancel door must refuse
        # it and point at the refund seam instead of cancelling as unpaid.
        held = self._make_order(
            self.buyer,
            status="pending",
            payment_status="captured",
            razorpay_payment_id="pay_HELD_CANCEL",
            paid_at=timezone.now(),
        )
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}{held.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["code"], "conflict")
        self.assertIn("refund", res.data["error"])
        # #79 PR4: exact v1 hint, never the legacy alias.
        self.assertIn("POST /api/v1/admin/orders/<id>/refund/", res.data["error"])
        self.assertNotIn("/api/admin/orders/", res.data["error"])
        held.refresh_from_db()
        self.assertEqual(held.status, "pending")
        self.assertIsNone(held.cancelled_at)

        # A confirmed paid order keeps the machine's own refusal wording:
        # the held-capture guard answers only the pending shape.
        paid = self._make_order(
            self.buyer,
            status="confirmed",
            payment_status="captured",
            razorpay_payment_id="pay_PAID_CANCEL",
        )
        res = self.client.post(f"{self.LIST_URL}{paid.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        self.assertIn("cannot be cancelled from status 'confirmed'", res.data["error"])
        self.assertNotIn("held against", res.data["error"])
        paid.refresh_from_db()
        self.assertEqual(paid.status, "confirmed")

    def test_cancel_rejects_delivered_order(self):
        delivered = self._make_order(self.buyer, status="delivered")
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}{delivered.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        delivered.refresh_from_db()
        self.assertEqual(delivered.status, "delivered")

    def test_cancel_is_idempotent_on_an_already_cancelled_order(self):
        from django.contrib.admin.models import LogEntry

        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        first = self.client.post(f"{self.LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(first.status_code, 200, first.data)
        self.order.refresh_from_db()
        stamped = self.order.cancelled_at
        second = self.client.post(f"{self.LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["message"], "Order is already cancelled")
        self.order.refresh_from_db()
        self.assertEqual(self.order.cancelled_at, stamped)
        self.assertEqual(LogEntry.objects.count(), 1)

    def test_cancel_unknown_order_is_404(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.LIST_URL}999999/cancel/")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.data["code"], "not_found")

    def test_cancel_served_on_v1_admin_mirror(self):
        support = self._user_with_role("supp", ROLE_SUPPORT)
        self.client.force_authenticate(support)
        res = self.client.post(f"{self.V1_LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "cancelled")


@tag("orders")
class BulkSetStatusRaceGuardTests(ApiTestCase):
    """The bulk updater's UPDATE must re-apply the status__in predicate so an out-of-set row can never be swept; the pk snapshot is materialised, a concurrent actor flips one row, then the UPDATE runs."""

    def test_out_of_set_row_is_never_swept_by_the_bulk_update(self):
        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.db import models as django_models
        from django.test import RequestFactory

        admin = OrderAdmin(Order, admin_site)
        staff = self.make_staff()
        request = RequestFactory().post("/admin/orders/order/")
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)

        victim = Order.objects.create(
            user=self.make_user("race_buyer"),
            full_name="V",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )
        control = Order.objects.create(
            user=victim.user,
            full_name="C",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )

        class RacingQuerySet(django_models.QuerySet):
            raced = False

            def values_list(self, *args, **kwargs):
                pks = list(super().values_list(*args, **kwargs))
                if not RacingQuerySet.raced:
                    RacingQuerySet.raced = True
                    # The pk snapshot is taken, then a concurrent actor legally flips the victim before the UPDATE
                    # runs.
                    victim.status = "cancelled"
                    victim.save(update_fields=["status"])
                return pks

        admin._bulk_set_status(request, RacingQuerySet(Order), "confirmed")

        victim.refresh_from_db()
        control.refresh_from_db()
        self.assertEqual(victim.status, "cancelled")
        self.assertEqual(control.status, "confirmed")

        self.assertFalse(
            OrderStatusEvent.objects.filter(
                order=victim, to_status="confirmed"
            ).exists()
        )
        swept_event = OrderStatusEvent.objects.get(order=control)
        self.assertEqual(swept_event.from_status, "pending")
        self.assertEqual(swept_event.to_status, "confirmed")


@tag("orders")
class OrderStateSourceTests(SimpleTestCase):
    """orders.state is the single source of truth for the order machine: the constants are aliases of the same objects, and the current edges are pinned so a redefined copy cannot go unnoticed."""

    def test_machine_constants_are_single_sourced(self):
        from orders import admin as orders_admin
        from orders.views import admin as orders_views_admin

        self.assertIs(Order.STATUS_CHOICES, order_state.STATUS_CHOICES)
        self.assertIs(orders_admin.ALLOWED_TRANSITIONS, order_state.ALLOWED_TRANSITIONS)
        self.assertIs(orders_admin.transition_allowed, order_state.transition_allowed)
        self.assertIs(
            orders_views_admin.ALLOWED_TRANSITIONS, order_state.ALLOWED_TRANSITIONS
        )
        self.assertIs(
            orders_views_admin.transition_allowed, order_state.transition_allowed
        )
        self.assertIs(
            orders_views_admin.ADMIN_FULFILMENT_NEXT,
            order_state.ADMIN_FULFILMENT_NEXT,
        )

    def test_transition_allowed_pins_the_current_machine(self):
        for old, new in [
            ("pending", "confirmed"),
            ("pending", "cancelled"),
            ("confirmed", "shipped"),
            ("shipped", "delivered"),
        ]:
            with self.subTest(old=old, new=new):
                self.assertTrue(order_state.transition_allowed(old, new))
        for old, new in [
            ("pending", "shipped"),
            ("confirmed", "cancelled"),
            ("confirmed", "delivered"),
            ("shipped", "confirmed"),
            ("delivered", "pending"),
            ("cancelled", "pending"),
            ("unknown", "confirmed"),
        ]:
            with self.subTest(old=old, new=new):
                self.assertFalse(order_state.transition_allowed(old, new))
        for old in ("pending", "confirmed", "shipped", "delivered", "cancelled"):
            with self.subTest(old=old):
                self.assertTrue(order_state.transition_allowed(old, old))

    def test_admin_fulfilment_next_pins_the_one_step_map(self):
        self.assertEqual(
            order_state.ADMIN_FULFILMENT_NEXT,
            {"pending": "confirmed", "confirmed": "shipped", "shipped": "delivered"},
        )

    def test_backfill_mapping_is_total_over_legacy_statuses(self):
        self.assertEqual(
            set(order_state.LEGACY_STATUS_DIMENSIONS),
            {s for s, _ in Order.STATUS_CHOICES},
        )

    def test_payment_transition_table_pins_the_retry_semantics(self):
        """The payment dimension moves only along declared edges: pending -> failed and failed -> captured keep a failed payment retryable, while money that never arrived cannot refund."""
        for old, new in [
            ("pending", "captured"),
            ("pending", "failed"),
            ("failed", "captured"),
            ("captured", "partially_refunded"),
            ("captured", "refunded"),
            ("partially_refunded", "refunded"),
        ]:
            with self.subTest(old=old, new=new):
                self.assertTrue(order_state.payment_transition_allowed(old, new))
        for old, new in [
            ("pending", "refunded"),
            ("captured", "failed"),
            ("failed", "refunded"),
            ("refunded", "captured"),
            ("unknown", "captured"),
        ]:
            with self.subTest(old=old, new=new):
                self.assertFalse(order_state.payment_transition_allowed(old, new))
        for old, _ in order_state.PAYMENT_STATUS_CHOICES:
            with self.subTest(old=old):
                self.assertTrue(order_state.payment_transition_allowed(old, old))

    def test_payment_dimension_table_is_total_over_choices(self):
        self.assertEqual(
            set(order_state.PAYMENT_ALLOWED_TRANSITIONS),
            {v for v, _ in order_state.PAYMENT_STATUS_CHOICES},
        )

    def test_payment_method_vocabulary_and_failure_trigger_registered(self):
        self.assertEqual(
            {v for v, _ in order_state.PAYMENT_METHOD_CHOICES},
            {order_state.PAYMENT_METHOD_PREPAID, order_state.PAYMENT_METHOD_COD},
        )
        self.assertIn(
            order_state.TRIGGER_PAYMENT_FAILED,
            [t for t, _ in order_state.STATUS_EVENT_TRIGGERS],
        )


@tag("orders")
class PaymentMethodExposureTests(OrderTestBase):
    def test_checkout_defaults_to_prepaid_and_exposes_it_read_only(self):
        order = self.create_order()
        self.assertEqual(order.payment_method, order_state.PAYMENT_METHOD_PREPAID)

        listing = self.client.get("/api/v1/store/orders/")
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(listing.data["results"][0]["payment_method"], "prepaid")
        detail = self.client.get(f"/api/v1/store/orders/{order.id}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["payment_method"], "prepaid")

        self.assertIn("payment_method", OrderSerializer.Meta.fields)
        self.assertIn("payment_method", OrderSerializer.Meta.read_only_fields)


@tag("orders")
class LifecycleDimensionsFieldTests(OrderTestBase):
    EXPECTED_DIMENSIONS = {
        "pending": ("pending", "unfulfilled"),
        "confirmed": ("captured", "unfulfilled"),
        "shipped": ("captured", "fulfilled"),
        "delivered": ("captured", "fulfilled"),
        "cancelled": ("pending", "unfulfilled"),
    }

    def test_every_legacy_status_maps_to_both_dimensions(self):
        payment_values = {v for v, _ in order_state.PAYMENT_STATUS_CHOICES}
        fulfilment_values = {v for v, _ in order_state.FULFILMENT_STATUS_CHOICES}
        for legacy_status in [s for s, _ in Order.STATUS_CHOICES]:
            with self.subTest(legacy_status=legacy_status):
                payment, fulfilment = order_state.LEGACY_STATUS_DIMENSIONS[
                    legacy_status
                ]
                self.assertEqual(
                    (payment, fulfilment),
                    self.EXPECTED_DIMENSIONS[legacy_status],
                )
                self.assertIn(payment, payment_values)
                self.assertIn(fulfilment, fulfilment_values)

    def test_dimension_helpers_agree_with_the_mapping(self):
        for legacy_status, (payment, fulfilment) in self.EXPECTED_DIMENSIONS.items():
            with self.subTest(legacy_status=legacy_status):
                self.assertEqual(order_state.payment_for_status(legacy_status), payment)
                self.assertEqual(
                    order_state.fulfilment_for_status(legacy_status), fulfilment
                )

    def test_new_orders_start_pending_and_unfulfilled(self):
        order = self.create_order()

        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

    def test_dimensions_exposed_read_only_in_order_serializer(self):
        self.assertIn("payment_status", OrderSerializer.Meta.fields)
        self.assertIn("fulfilment_status", OrderSerializer.Meta.fields)
        self.assertIn("payment_status", OrderSerializer.Meta.read_only_fields)
        self.assertIn("fulfilment_status", OrderSerializer.Meta.read_only_fields)

        order = self.create_order()

        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 200, res.data)
        row = next(r for r in res.data["results"] if r["id"] == order.id)
        self.assertEqual(row["payment_status"], "pending")
        self.assertEqual(row["fulfilment_status"], "unfulfilled")


@tag("orders")
class LifecycleBackfillMigrationTests(TransactionTestCase):
    def test_0012_backfills_both_dimensions_for_every_legacy_status(self):
        call_command("migrate", "orders", "0011", verbosity=0, interactive=False)
        user_id = User.objects.create_user(
            "backfill10", "backfill10@example.com", "S3cure-Passphrase!"
        ).id
        # The dimension columns do not exist at 0011, so raw SQL is the only honest way to reproduce a
        # pre-dimension row.
        with connection.cursor() as cursor:
            for legacy_status in [s for s, _ in order_state.STATUS_CHOICES]:
                cursor.execute(
                    "INSERT INTO orders_order (user_id, full_name, phone, address,"
                    " city, state, pincode, status, currency, discount_amount,"
                    " total_amount, created_at, updated_at)"
                    " VALUES (%s, %s, '1', 'a', 'c', 's', '1', %s, 'INR',"
                    " 0, 100.00, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                    [user_id, f"Backfill-{legacy_status}", legacy_status],
                )

        # Same reasoning as CurrencyBackfillMigrationTests: a full migrate, because the backwards leg
        # stripped every app outside the orders closure.
        call_command("migrate", verbosity=0, interactive=False)

        for legacy_status, (
            payment,
            fulfilment,
        ) in order_state.LEGACY_STATUS_DIMENSIONS.items():
            with self.subTest(legacy_status=legacy_status):
                order = Order.objects.get(full_name=f"Backfill-{legacy_status}")
                self.assertEqual(order.payment_status, payment)
                self.assertEqual(order.fulfilment_status, fulfilment)


@tag("orders")
class LifecycleWiringTests(OrderTestBase):
    """The writers keep both dimension fields in sync with the legacy status; the payment dimension moves only with payment events, and admin never touches it."""

    def _verify_payload(self, order):
        return {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_DIM001",
            "razorpay_signature": "sig",
        }

    def _admin_client(self):
        if not User.objects.filter(username="dimboss").exists():
            User.objects.create_superuser(
                "dimboss", "dimboss@example.com", "S3cure-Passphrase!"
            )
        admin_client = self.fresh_client()
        self.assertTrue(
            admin_client.login(username="dimboss", password="S3cure-Passphrase!")
        )
        return admin_client

    def _run_admin_action(self, action, orders):
        admin_client = self._admin_client()
        return admin_client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def _staff_client(self, username):
        from django.contrib.auth.models import Group

        from common.roles import ROLE_SUPPORT

        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def _order_with_status(self, user, status):
        """A row exactly as the writers leave it: status AND both dimension columns per the state mapping; a status-only update would strand them stale."""
        order = Order.objects.create(
            user=user,
            full_name="Dim Buyer",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
            status=status,
            payment_status=order_state.payment_for_status(status),
            fulfilment_status=order_state.fulfilment_for_status(status),
        )
        return order

    def test_verify_payment_captures_the_payment_dimension(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_DIM")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

    def test_verify_rollback_leaves_the_payment_dimension_pending(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_DIMRB")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.client.raise_request_exception = False
        with mock.patch.object(AuditEvent, "record", side_effect=RuntimeError("down")):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order),
                format="json",
            )
        self.assertEqual(res.status_code, 500)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

    # Admin syncs fulfilment_status and must NEVER set payment_status.

    def test_admin_change_form_moves_dimension_with_the_status(self):
        order = self._order_with_status(self.buyer, "confirmed")
        _attach_order_item(order, self.product)
        admin_client = self._admin_client()

        res = admin_client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "shipped",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        self.assertEqual(order.payment_status, "captured")

    def test_admin_change_form_same_status_edit_keeps_a_partial_fulfilment(self):
        # A parcel aggregate can leave the row partially fulfilled (#66 S4);
        # editing customer details without touching the status must not
        # re-derive fulfilment from the legacy status map.
        order = self._order_with_status(self.buyer, "confirmed")
        _attach_order_item(order, self.product)
        order.status = "shipped"
        order.fulfilment_status = "partially_fulfilled"
        order.save(update_fields=["status", "fulfilment_status"])
        admin_client = self._admin_client()

        res = admin_client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": "9876543210",
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "shipped",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "partially_fulfilled")

    def test_admin_change_form_stamps_the_shipping_event_timestamps(self):
        order = self._order_with_status(self.buyer, "confirmed")
        _attach_order_item(order, self.product)
        admin_client = self._admin_client()

        res = admin_client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "shipped",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertIsNotNone(order.shipped_at)
        self.assertIsNotNone(order.fulfilled_at)
        self.assertIsNone(order.delivered_at)

    def test_admin_change_form_illegal_transition_moves_nothing(self):
        order = self._order_with_status(self.buyer, "shipped")
        admin_client = self._admin_client()

        res = admin_client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "cancelled",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")

    def test_bulk_ship_syncs_dimension_per_row_and_skips_out_of_set(self):
        confirmed = self._order_with_status(self.buyer, "confirmed")
        pending = self._order_with_status(self.buyer, "pending")
        _attach_order_item(confirmed, self.product)

        res = self._run_admin_action("mark_shipped", [confirmed, pending])
        self.assertEqual(res.status_code, 200)
        confirmed.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(confirmed.status, "shipped")
        self.assertEqual(confirmed.fulfilment_status, "fulfilled")
        self.assertEqual(confirmed.payment_status, "captured")
        self.assertEqual(pending.status, "pending")
        self.assertEqual(pending.fulfilment_status, "unfulfilled")

    def test_a_self_save_does_not_invent_a_shipping_event_timestamp(self):
        order = self._order_with_status(self.buyer, "confirmed")
        _attach_order_item(order, self.product)
        admin_client = self._admin_client()
        form = {
            "user": order.user_id,
            "full_name": order.full_name,
            "phone": order.phone,
            "address": order.address,
            "city": order.city,
            "state": order.state,
            "pincode": order.pincode,
            "status": "shipped",
            "_save": "Save",
            "items-TOTAL_FORMS": "0",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
        }

        first = admin_client.post(
            f"/admin/orders/order/{order.id}/change/", form, follow=True
        )
        self.assertEqual(first.status_code, 200)
        order.refresh_from_db()
        self.assertIsNotNone(order.shipped_at)
        self.assertIsNotNone(order.fulfilled_at)

        # A legacy row with no event times and a self-save: the save is not
        # the event, so it must not invent one. Clear the stamps to put the
        # row back in that legacy state.
        Order.objects.filter(pk=order.pk).update(shipped_at=None, fulfilled_at=None)
        again = admin_client.post(
            f"/admin/orders/order/{order.id}/change/", form, follow=True
        )
        self.assertEqual(again.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertIsNone(order.shipped_at)
        self.assertIsNone(order.fulfilled_at)

        # Nor does a save that does not write the status column: the
        # in-memory status is not the event.
        order.status = "delivered"
        order.save(update_fields=["updated_at"])
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertIsNone(order.delivered_at)

    def test_a_stale_admin_save_preserves_committed_delivery_timestamps(self):
        # The admin form loads the shipped order; fulfilment commits the
        # delivery (stamping delivered_at) before the form saves. The stale
        # instance must not overwrite the committed stamp with its NULL.
        from orders.admin import OrderAdmin
        from orders.state import fulfilment_for_status

        order = self._order_with_status(self.buyer, "shipped")
        _attach_order_item(order, self.product)
        admin_client = self._admin_client()
        original_save_model = OrderAdmin.save_model

        def delivering_save_model(admin_self, request, obj, form, change):
            fresh = Order.objects.get(pk=obj.pk)
            fresh.status = "delivered"
            fresh.fulfilment_status = fulfilment_for_status("delivered")
            fresh.save()
            return original_save_model(admin_self, request, obj, form, change)

        with mock.patch.object(OrderAdmin, "save_model", delivering_save_model):
            res = admin_client.post(
                f"/admin/orders/order/{order.id}/change/",
                {
                    "user": order.user_id,
                    "full_name": order.full_name,
                    "phone": order.phone,
                    "address": order.address,
                    "city": order.city,
                    "state": order.state,
                    "pincode": order.pincode,
                    "status": "delivered",
                    "_save": "Save",
                    "items-TOTAL_FORMS": "0",
                    "items-INITIAL_FORMS": "0",
                    "items-MIN_NUM_FORMS": "0",
                    "items-MAX_NUM_FORMS": "1000",
                },
                follow=True,
            )

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertIsNotNone(order.delivered_at)

        # The update_fields writer gets the same preservation: a stale NULL
        # in a written timestamp column restores the committed value.
        stale = Order.objects.get(pk=order.pk)
        stale.delivered_at = None
        stale.save(update_fields=["delivered_at"])
        order.refresh_from_db()
        self.assertIsNotNone(order.delivered_at)

    def test_admin_refusals_keep_the_status_and_stamp_nothing(self):
        self.assertTrue(
            hasattr(Order, "stamp_fulfilment_event"),
            "fulfilment timestamp writer missing",
        )
        admin_client = self._admin_client()
        form = {
            "user": self.buyer.pk,
            "full_name": "Dim Buyer",
            "phone": "1",
            "address": "a",
            "city": "c",
            "state": "s",
            "pincode": "1",
            "_save": "Save",
            "items-TOTAL_FORMS": "0",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
        }

        # An illegal edge is refused before any stamp.
        illegal = self._order_with_status(self.buyer, "shipped")
        _attach_order_item(illegal, self.product)
        res = admin_client.post(
            f"/admin/orders/order/{illegal.id}/change/",
            {**form, "status": "cancelled"},
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        illegal.refresh_from_db()
        self.assertEqual(illegal.status, "shipped")
        self.assertIsNone(illegal.cancelled_at)

        # An unmet precondition is refused before any stamp too.
        blocked = self._order_with_status(self.buyer, "confirmed")
        res = admin_client.post(
            f"/admin/orders/order/{blocked.id}/change/",
            {**form, "status": "shipped"},
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        blocked.refresh_from_db()
        self.assertEqual(blocked.status, "confirmed")
        self.assertIsNone(blocked.shipped_at)
        self.assertIsNone(blocked.fulfilled_at)

    def test_bulk_ship_stamps_the_shipping_event_timestamps(self):
        confirmed = self._order_with_status(self.buyer, "confirmed")
        _attach_order_item(confirmed, self.product)

        res = self._run_admin_action("mark_shipped", [confirmed])
        self.assertEqual(res.status_code, 200)
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, "shipped")
        self.assertIsNotNone(confirmed.shipped_at)
        self.assertIsNotNone(confirmed.fulfilled_at)
        self.assertIsNone(confirmed.delivered_at)

    def test_admin_bulk_cancel_keeps_the_payment_dimension_untouched(self):
        order = self.create_order()

        res = self._run_admin_action("cancel_pending", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.fulfilment_status, "unfulfilled")
        self.assertEqual(order.payment_status, "pending")

    def test_json_seam_fulfil_walk_syncs_fulfilment_dimension(self):
        order = self.create_order()
        support = self._staff_client("dimsupp")

        # PR162-delta1: capture lands after confirm (pending+captured = held).
        for expected_status, expected_fulfilment in (
            ("confirmed", "unfulfilled"),
            ("shipped", "fulfilled"),
            ("delivered", "fulfilled"),
        ):
            if expected_status == "shipped":
                order.payment_status = "captured"
                order.save(update_fields=["payment_status"])
            res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["status"], expected_status)
            order.refresh_from_db()
            self.assertEqual(order.status, expected_status)
            self.assertEqual(order.fulfilment_status, expected_fulfilment)

    def test_json_seam_cancel_syncs_fulfilment_dimension(self):
        order = self.create_order()
        support = self._staff_client("dimcancel")

        res = support.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.fulfilment_status, "unfulfilled")
        self.assertEqual(order.payment_status, "pending")

    def test_serializer_shows_updated_dimensions_after_transitions(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_DIMSER")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)

        support = self._staff_client("dimser")
        for _ in range(2):
            res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
            self.assertEqual(res.status_code, 200, res.data)

        detail = support.get(f"/api/v1/admin/orders/{order.id}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["payment_status"], "captured")
        self.assertEqual(detail.data["fulfilment_status"], "fulfilled")

        listing = self.client.get("/api/v1/store/orders/")
        self.assertEqual(listing.status_code, 200, listing.data)
        row = next(r for r in listing.data["results"] if r["id"] == order.id)
        self.assertEqual(row["payment_status"], "captured")
        self.assertEqual(row["fulfilment_status"], "fulfilled")


@tag("orders")
class TransitionAuditTrailTests(OrderTestBase):
    """Every legal transition appends one immutable OrderStatusEvent row inside the SAME transaction as the transition; append-only means a rolled-back writer leaves no event."""

    def _verify_payload(self, order):
        return {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_AUD001",
            "razorpay_signature": "sig",
        }

    def _admin_login(self):
        if not User.objects.filter(username="auditboss").exists():
            User.objects.create_superuser(
                "auditboss", "auditboss@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username="auditboss", password="S3cure-Passphrase!")
        )

    def _admin_user(self):
        return User.objects.get(username="auditboss")

    def _run_admin_action(self, action, orders):
        self._admin_login()
        return self.client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def _staff_client(self, username):
        from django.contrib.auth.models import Group

        from common.roles import ROLE_SUPPORT

        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def _order_with_status(self, user, status):
        """A row exactly as the writers leave it, status plus dimension mapping; .update() deliberately bypasses auto_now, which is the staleness the per-row rework fixes."""
        order = Order.objects.create(
            user=user,
            full_name="Audit Buyer",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
            status=status,
            payment_status=order_state.payment_for_status(status),
            fulfilment_status=order_state.fulfilment_for_status(status),
        )
        return order

    def test_checkout_appends_the_creation_event(self):
        """Creation is the lifecycle's first transition, so the trail opens at checkout."""
        order = self.create_order()
        events = list(order.status_events.all())
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsNone(event.from_status)
        self.assertEqual(event.to_status, "pending")
        self.assertEqual(event.actor, self.buyer)
        self.assertEqual(event.trigger, order_state.TRIGGER_ORDER_CREATE)
        self.assertIsNotNone(event.created_at)

    def test_verify_payment_appends_the_transition_event(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_AUDV")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        events = list(order.status_events.order_by("created_at", "id"))
        self.assertEqual([e.to_status for e in events], ["pending", "confirmed"])
        transition = events[-1]
        self.assertEqual(transition.from_status, "pending")
        self.assertEqual(transition.to_status, "confirmed")
        # No admin acts on this path: the trigger records the source and the actor stays NULL.
        self.assertIsNone(transition.actor)
        self.assertEqual(transition.trigger, order_state.TRIGGER_PAYMENT_VERIFY)

    def test_failed_verify_appends_the_payment_failed_event(self):
        """The failed attempt IS audited: the order status did not move, so the row records from == to with the payment-failure trigger and a NULL actor."""
        order = self.create_order()
        client_mock = self.razorpay_mock(order_id="order_AUDFAIL")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.razorpay_fail_signature(client_mock)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            self._verify_payload(order),
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        events = list(order.status_events.order_by("created_at", "id"))
        self.assertEqual(
            [(e.from_status, e.to_status) for e in events],
            [(None, "pending"), ("pending", "pending")],
        )
        failure = events[-1]
        self.assertEqual(failure.trigger, order_state.TRIGGER_PAYMENT_FAILED)
        self.assertIsNone(failure.actor)
        self.assertEqual(
            list(order.status_events.values_list("to_status", flat=True)),
            ["pending", "pending"],
        )

    def test_verify_rollback_takes_the_event_with_it(self):
        """Rollback-together: the event rides verify_payment's atomic block, so an audit-layer failure reverts both."""
        order = self.create_order()
        self.razorpay_mock(order_id="order_AUDRB")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.client.raise_request_exception = False
        with mock.patch.object(AuditEvent, "record", side_effect=RuntimeError("down")):
            res = self.client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order),
                format="json",
            )
        self.assertEqual(res.status_code, 500)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.status_events.count(), 1)

    def _change_form_post(self, order, status):
        return self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": status,
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

    def test_admin_change_form_appends_one_event_per_legal_transition(self):
        self._admin_login()
        order = self._order_with_status(self.buyer, "pending")

        res = self._change_form_post(order, "cancelled")
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")

        event = order.status_events.exclude(
            trigger=order_state.TRIGGER_ORDER_CREATE
        ).get()
        self.assertEqual(event.from_status, "pending")
        self.assertEqual(event.to_status, "cancelled")
        self.assertEqual(event.actor, self._admin_user())
        self.assertEqual(event.trigger, order_state.TRIGGER_ADMIN_CHANGE_FORM)

    def test_admin_change_form_skips_noop_saves_and_illegal_moves(self):
        self._admin_login()
        confirmed = self._order_with_status(self.buyer, "confirmed")
        shipped = self._order_with_status(self.buyer, "shipped")

        res = self._change_form_post(confirmed, "confirmed")
        self.assertEqual(res.status_code, 200)
        res = self._change_form_post(shipped, "cancelled")
        self.assertEqual(res.status_code, 200)

        self.assertEqual(confirmed.status_events.count(), 0)
        self.assertEqual(shipped.status_events.count(), 0)

    def test_admin_change_form_failed_audit_write_reverts_the_transition(self):
        """Rollback-together for the change form: a failing event write rolls the whole save back with it."""
        self._admin_login()
        self.client.raise_request_exception = False
        order = self._order_with_status(self.buyer, "pending")
        with mock.patch.object(
            OrderStatusEvent.objects,
            "create",
            side_effect=RuntimeError("audit down"),
        ):
            res = self._change_form_post(order, "confirmed")
        self.assertEqual(res.status_code, 500)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.status_events.count(), 0)

    def test_bulk_action_appends_per_row_events_with_fresh_updated_at(self):
        confirmed = self._order_with_status(self.buyer, "confirmed")
        pending = self._order_with_status(self.buyer, "pending")
        _attach_order_item(confirmed, self.product)
        stale_updated_at = confirmed.updated_at

        res = self._run_admin_action("mark_shipped", [confirmed, pending])
        self.assertEqual(res.status_code, 200)
        confirmed.refresh_from_db()
        pending.refresh_from_db()

        self.assertEqual(confirmed.status, "shipped")
        # Per-row saves fire auto_now: updated_at is fresh.
        self.assertGreater(confirmed.updated_at, stale_updated_at)

        event = confirmed.status_events.get()
        self.assertEqual(event.from_status, "confirmed")
        self.assertEqual(event.to_status, "shipped")
        self.assertEqual(event.actor, self._admin_user())
        self.assertEqual(event.trigger, order_state.TRIGGER_ADMIN_BULK_ACTION)

        self.assertEqual(pending.status, "pending")
        self.assertEqual(pending.status_events.count(), 0)

    def test_bulk_cancel_appends_events(self):
        order = self.create_order()

        res = self._run_admin_action("cancel_pending", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")

        cancel_event = order.status_events.exclude(
            trigger=order_state.TRIGGER_ORDER_CREATE
        ).get()
        self.assertEqual(cancel_event.from_status, "pending")
        self.assertEqual(cancel_event.to_status, "cancelled")
        self.assertEqual(cancel_event.actor, self._admin_user())
        self.assertEqual(cancel_event.trigger, order_state.TRIGGER_ADMIN_BULK_ACTION)

    def test_json_seam_fulfil_appends_events_with_the_staff_actor(self):
        order = self.create_order()
        support = self._staff_client("auditsupp")

        res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        # PR162-delta1: capture lands after confirm (pending+captured = held).
        order.payment_status = "captured"
        order.save(update_fields=["payment_status"])
        res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)

        events = order.status_events.filter(
            trigger=order_state.TRIGGER_ADMIN_API_FULFIL
        ).order_by("created_at", "id")
        self.assertEqual(
            [(e.from_status, e.to_status) for e in events],
            [("pending", "confirmed"), ("confirmed", "shipped")],
        )
        for event in events:
            self.assertEqual(event.actor, User.objects.get(username="auditsupp"))

    def test_json_seam_cancel_appends_event_and_replay_appends_nothing(self):
        order = self.create_order()
        support = self._staff_client("auditcancel")

        res = support.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        res = support.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)

        cancel_events = order.status_events.filter(
            trigger=order_state.TRIGGER_ADMIN_API_CANCEL
        )
        self.assertEqual(cancel_events.count(), 1)
        event = cancel_events.get()
        self.assertEqual(event.from_status, "pending")
        self.assertEqual(event.to_status, "cancelled")
        self.assertEqual(event.actor, User.objects.get(username="auditcancel"))

    def test_cancel_pending_skips_a_row_flipped_after_the_snapshot(self):
        """A row that flips pending -> confirmed between the pk snapshot and the per-row write is a PAID order by then, so it must be skipped with no audit row."""
        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.db import models as django_models
        from django.test import RequestFactory

        admin = OrderAdmin(Order, admin_site)
        staff = self.make_staff()
        request = RequestFactory().post("/admin/orders/order/")
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)

        victim = Order.objects.create(
            user=self.buyer,
            full_name="V",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )
        control = Order.objects.create(
            user=self.buyer,
            full_name="C",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )

        class CancellingQuerySet(django_models.QuerySet):
            raced = False

            def values_list(self, *args, **kwargs):
                pks = list(super().values_list(*args, **kwargs))
                if not CancellingQuerySet.raced:
                    CancellingQuerySet.raced = True
                    # The snapshot saw both rows pending; the victim gets paid before the write runs.
                    victim.status = "confirmed"
                    victim.save(update_fields=["status"])
                return pks

        admin.cancel_pending(request, CancellingQuerySet(Order))

        victim.refresh_from_db()
        control.refresh_from_db()
        self.assertEqual(victim.status, "confirmed")
        self.assertEqual(control.status, "cancelled")
        self.assertFalse(
            OrderStatusEvent.objects.filter(
                order=victim, to_status="cancelled"
            ).exists()
        )
        self.assertTrue(
            OrderStatusEvent.objects.filter(
                order=control, to_status="cancelled"
            ).exists()
        )

    def test_events_are_append_only(self):
        order = self.create_order()
        event = order.status_events.get()
        event.to_status = "confirmed"
        with self.assertRaisesRegex(TypeError, "append-only"):
            event.save()
        event.refresh_from_db()
        self.assertEqual(event.to_status, "pending")

    def test_admin_surface_is_view_only(self):
        from django.contrib.admin import site as admin_site
        from django.test import RequestFactory

        from orders.admin import OrderStatusEventAdmin

        order = self.create_order()
        event = order.status_events.get()
        event_admin = OrderStatusEventAdmin(OrderStatusEvent, admin_site)

        staff = self.make_staff()
        request = RequestFactory().post("/admin/")
        request.user = staff
        self.assertTrue(event_admin.has_view_permission(request))
        self.assertFalse(event_admin.has_add_permission(request))
        self.assertFalse(event_admin.has_change_permission(request, event))
        self.assertFalse(event_admin.has_delete_permission(request, event))

        self._admin_login()
        request.user = self._admin_user()
        self.assertFalse(event_admin.has_add_permission(request))
        self.assertFalse(event_admin.has_delete_permission(request))

        for field in (
            "order",
            "from_status",
            "to_status",
            "actor",
            "trigger",
            "created_at",
        ):
            self.assertIn(field, OrderStatusEventAdmin.readonly_fields)

    def test_event_model_pins(self):
        self.assertEqual(
            OrderStatusEvent._meta.get_field("trigger").choices,
            order_state.STATUS_EVENT_TRIGGERS,
        )
        self.assertEqual(OrderStatusEvent._meta.ordering, ("-created_at", "-id"))
        self.assertEqual(OrderStatusEvent._meta.verbose_name, "order status event")
        order = self.create_order()
        event = order.status_events.get()
        self.assertEqual(
            str(event),
            f"{order.id}: None->pending ({order_state.TRIGGER_ORDER_CREATE})",
        )


@tag("orders")
class ShippedPreconditionTests(OrderTestBase):
    """The machine gate still owns WHICH moves are legal; the precondition registry owns WHAT must be true about the row, and every writer that can reach shipped evaluates it."""

    def _admin_login(self):
        if not User.objects.filter(username="shipboss").exists():
            User.objects.create_superuser(
                "shipboss", "shipboss@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username="shipboss", password="S3cure-Passphrase!")
        )

    def _run_admin_action(self, action, orders):
        self._admin_login()
        return self.client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def _staff_client(self, username):
        from django.contrib.auth.models import Group

        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def _confirmed_row(self, *, paid, with_item):
        """A confirmed row as its writers leave it; with_item=False deletes the checkout lines to simulate the bare ORM rows no production writer produces."""
        order = self.create_order()
        order.status = "confirmed"
        order.payment_status = "captured" if paid else "pending"
        order.save(update_fields=["status", "payment_status"])
        if not with_item:
            order.items.all().delete()
        order.refresh_from_db()
        return order

    def _change_form_post(self, order, status_value):
        return self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": status_value,
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

    def test_bulk_ship_rejects_uncaptured_payment(self):
        from django.contrib import messages as django_messages

        unpaid = self._confirmed_row(paid=False, with_item=True)
        paid = self._confirmed_row(paid=True, with_item=True)

        res = self._run_admin_action("mark_shipped", [unpaid, paid])
        self.assertEqual(res.status_code, 200)
        unpaid.refresh_from_db()
        paid.refresh_from_db()
        self.assertEqual(paid.status, "shipped")
        self.assertEqual(unpaid.status, "confirmed")
        self.assertFalse(
            unpaid.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )
        self.assertTrue(
            paid.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )
        admin_warnings = [
            str(m)
            for m in django_messages.get_messages(res.wsgi_request)
            if m.level_tag == "warning"
        ]
        self.assertTrue(
            any("payment must be captured" in m for m in admin_warnings),
            admin_warnings,
        )

    def test_bulk_ship_rejects_itemless_order(self):
        itemless = self._confirmed_row(paid=True, with_item=False)
        itemful = self._confirmed_row(paid=True, with_item=True)

        res = self._run_admin_action("mark_shipped", [itemless, itemful])
        self.assertEqual(res.status_code, 200)
        itemless.refresh_from_db()
        itemful.refresh_from_db()
        self.assertEqual(itemful.status, "shipped")
        self.assertEqual(itemless.status, "confirmed")
        self.assertFalse(
            itemless.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )

    def test_bulk_ship_happy_path_moves_status_dimension_and_event(self):
        order = self._confirmed_row(paid=True, with_item=True)

        res = self._run_admin_action("mark_shipped", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        self.assertEqual(order.payment_status, "captured")
        event = order.status_events.exclude(
            trigger=order_state.TRIGGER_ORDER_CREATE
        ).get()
        self.assertEqual(event.from_status, "confirmed")
        self.assertEqual(event.to_status, "shipped")
        self.assertEqual(event.trigger, order_state.TRIGGER_ADMIN_BULK_ACTION)
        self.assertEqual(event.actor.username, "shipboss")

    def test_change_form_rejects_uncaptured_payment(self):
        order = self._confirmed_row(paid=False, with_item=True)
        self._admin_login()

        res = self._change_form_post(order, "shipped")
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertFalse(
            order.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )

    def test_change_form_rejects_itemless_order(self):
        order = self._confirmed_row(paid=True, with_item=False)
        self._admin_login()

        res = self._change_form_post(order, "shipped")
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertFalse(
            order.status_events.exclude(
                trigger=order_state.TRIGGER_ORDER_CREATE
            ).exists()
        )

    def test_change_form_delivers_itemless_order_without_preconditions(self):
        """Only the shipped edge carries preconditions: delivered registers none, so the registry is per-status, never a global gate."""
        # Reach shipped through the legal path (captured + items), then strip
        # the lines: the bare itemless row is the fixture, not a write the
        # save guard would ever allow.
        order = self._confirmed_row(paid=True, with_item=True)
        order.status = "shipped"
        order.save(update_fields=["status"])
        order.items.all().delete()
        order.refresh_from_db()
        self._admin_login()

        res = self._change_form_post(order, "delivered")
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")

    def test_json_seam_rejects_unpaid_ship_with_precondition_reasons(self):
        order = self._confirmed_row(paid=False, with_item=True)
        support = self._staff_client("shipseam")

        res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertIn("preconditions", res.data["details"])
        self.assertTrue(
            any("captured" in r for r in res.data["details"]["preconditions"]),
            res.data["details"],
        )

    def test_json_seam_ships_paid_itemful_order(self):
        order = self._confirmed_row(paid=True, with_item=True)
        support = self._staff_client("shipseamok")

        res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")

    def _cod_row(self, *, with_item=True, status_value="confirmed"):
        """A cash-on-delivery row (F3): born cod_pending -- cash promised at
        the door, nothing captured. The checkout row is prepaid/pending, and
        pending -> cod_pending is deliberately no FSM edge, so the fixture
        stamps the initial COD value the way a COD checkout writes it."""
        order = self.create_order()
        order.status = status_value
        order.payment_method = order_state.PAYMENT_METHOD_COD
        order.save(update_fields=["status", "payment_method"])
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE orders_order SET payment_status = 'cod_pending' WHERE id = %s",
                [order.pk],
            )
        if not with_item:
            order.items.all().delete()
        order.refresh_from_db()
        return order

    def test_cod_precondition_is_items_only(self):
        """The COD variant: no capture required pre-ship (money is collected at/after delivery), items still required."""
        cod = self._cod_row(with_item=True)
        self.assertEqual(order_state.precondition_failures(cod, "shipped"), [])
        itemless = self._cod_row(with_item=False)
        self.assertEqual(
            order_state.precondition_failures(itemless, "shipped"),
            ["order has no items to ship"],
        )
        prepaid = self._confirmed_row(paid=False, with_item=True)
        self.assertNotEqual(order_state.precondition_failures(prepaid, "shipped"), [])

    def test_cod_order_ships_through_the_bulk_writer_without_capture(self):
        """A COD confirmed row ships with payment_status still cod_pending through the standard audit + dimension contract; no parallel COD writer exists."""
        order = self._cod_row()

        res = self._run_admin_action("mark_shipped", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        event = order.status_events.exclude(
            trigger=order_state.TRIGGER_ORDER_CREATE
        ).get()
        self.assertEqual(event.from_status, "confirmed")
        self.assertEqual(event.to_status, "shipped")

    def test_cod_ship_fires_the_shipped_notification_hook(self):
        order = self._cod_row()

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = self._run_admin_action("mark_shipped", [order])

        self.assertEqual(res.status_code, 200)
        enqueue_mock.assert_called_once_with("order.shipped", {"order": order})

    def test_precondition_registry_shape_and_extension_point(self):
        """The shipped status carries exactly the two built-ins, extra checks register against a status and are evaluated by the same precondition_failures the writers call."""

        def _reject_all(order):
            return ["shipment section will replace this"]

        self.assertEqual(len(order_state.TRANSITION_PRECONDITIONS["shipped"]), 2)
        order = self._confirmed_row(paid=True, with_item=True)
        self.assertEqual(order_state.precondition_failures(order, "shipped"), [])
        self.assertEqual(order_state.precondition_failures(order, "delivered"), [])

        with mock.patch.dict(
            order_state.TRANSITION_PRECONDITIONS,
            {"shipped": [_reject_all]},
        ):
            self.assertEqual(
                order_state.precondition_failures(order, "shipped"),
                ["shipment section will replace this"],
            )
        self.assertEqual(len(order_state.TRANSITION_PRECONDITIONS["shipped"]), 2)

    def test_registered_hook_blocks_ship_through_the_bulk_writer(self):
        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        order = self._confirmed_row(paid=True, with_item=True)

        def _no_shipment_yet(row):
            return ["no shipment exists for this order"]

        admin = OrderAdmin(Order, admin_site)
        staff = self.make_staff()
        request = RequestFactory().post("/admin/orders/order/")
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)

        with mock.patch.dict(
            order_state.TRANSITION_PRECONDITIONS,
            {
                "shipped": order_state.TRANSITION_PRECONDITIONS["shipped"]
                + [_no_shipment_yet],
            },
        ):
            admin._bulk_set_status(request, Order.objects.all(), "shipped")

        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        admin_warnings = [str(m) for m in request._messages]
        self.assertTrue(
            any("no shipment exists" in m for m in admin_warnings),
            admin_warnings,
        )


@tag("orders")
class TransitionNotificationTests(OrderTestBase):
    """The shipped/delivered/cancelled transitions each enqueue ONE notification through the shared outbox seam, inside the transition's transaction -- never a send on the request thread."""

    def _paid_itemful_confirmed(self):
        """A confirmed row as verify_payment leaves it: captured payment and checkout lines, eligible for the shipped edge."""
        order = self.create_order()
        order.status = "confirmed"
        order.payment_status = "captured"
        order.save(update_fields=["status", "payment_status"])
        order.refresh_from_db()
        return order

    def _admin_login(self):
        if not User.objects.filter(username="notifyboss").exists():
            User.objects.create_superuser(
                "notifyboss", "notifyboss@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username="notifyboss", password="S3cure-Passphrase!")
        )

    def _run_admin_action(self, action, orders):
        self._admin_login()
        return self.client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def _change_form_post(self, order, status_value):
        return self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": status_value,
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

    def _staff_client(self, username):
        from django.contrib.auth.models import Group

        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def test_bulk_writers_fire_shipped_then_delivered_hooks(self):
        order = self._paid_itemful_confirmed()

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = self._run_admin_action("mark_shipped", [order])
            self.assertEqual(res.status_code, 200)
            enqueue_mock.assert_called_once_with("order.shipped", {"order": order})
            enqueue_mock.reset_mock()
            res = self._run_admin_action("mark_delivered", [order])
            self.assertEqual(res.status_code, 200)
            enqueue_mock.assert_called_once_with("order.delivered", {"order": order})
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")

    def test_change_form_ship_fires_the_shipped_hook(self):
        order = self._paid_itemful_confirmed()
        self._admin_login()

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = self._change_form_post(order, "shipped")
            self.assertEqual(res.status_code, 200)
            enqueue_mock.assert_called_once_with("order.shipped", {"order": order})
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")

    def test_seam_fulfil_fires_the_shipped_hook(self):
        order = self._paid_itemful_confirmed()
        support = self._staff_client("notifyfulfil")

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = support.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
            self.assertEqual(res.status_code, 200, res.data)
            enqueue_mock.assert_called_once_with("order.shipped", {"order": order})
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")

    def test_both_cancel_writers_fire_the_cancelled_hook(self):
        # Both rows are created on the buyer's session before the admin action replaces that session;
        # the cart is reseeded because an identical resubmission would replay the first order.
        bulk_order = self.create_order()
        self.seed_session_cart([(self.product, 1)])
        seam_order = self.create_order()
        support = self._staff_client("notifycancel")

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = self._run_admin_action("cancel_pending", [bulk_order])
            self.assertEqual(res.status_code, 200)
            enqueue_mock.assert_called_once_with(
                "order.cancelled", {"order": bulk_order}
            )
        bulk_order.refresh_from_db()
        self.assertEqual(bulk_order.status, "cancelled")

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = support.post(f"/api/v1/admin/orders/{seam_order.id}/cancel/")
            self.assertEqual(res.status_code, 200, res.data)
            enqueue_mock.assert_called_once_with(
                "order.cancelled", {"order": seam_order}
            )
        seam_order.refresh_from_db()
        self.assertEqual(seam_order.status, "cancelled")

    def test_hook_exception_leaves_the_transition_and_event_committed(self):
        """The notify site sits inside the writer's transaction but is failure-swallowing: an enqueue that raises fails neither the request, the transition, nor its audit row."""
        order = self._paid_itemful_confirmed()

        with mock.patch.object(
            notifications,
            "enqueue",
            side_effect=RuntimeError("outbox down"),
        ):
            res = self._run_admin_action("mark_shipped", [order])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        event = order.status_events.exclude(
            trigger=order_state.TRIGGER_ORDER_CREATE
        ).get()
        self.assertEqual(event.from_status, "confirmed")
        self.assertEqual(event.to_status, "shipped")

    def test_non_hooked_transitions_fire_nothing(self):
        confirmed = self.create_order()

        with mock.patch.object(notifications, "enqueue") as enqueue_mock:
            res = self._run_admin_action("mark_confirmed", [confirmed])
            self.assertEqual(res.status_code, 200)
            confirmed.refresh_from_db()
            self.assertEqual(confirmed.status, "confirmed")
            enqueue_mock.assert_not_called()

    def test_hook_map_pins_the_contract(self):
        """The hook set is exactly the three lifecycle transitions the side-effect contract covers; a fourth must be added deliberately, not by drift."""
        self.assertEqual(
            order_events.TRANSITION_EVENTS,
            {
                "shipped": "order.shipped",
                "delivered": "order.delivered",
                "cancelled": "order.cancelled",
            },
        )
        # confirmed is deliberately unhooked: verify_payment's own order.paid dispatch owns the payment
        # notification.
        self.assertNotIn("confirmed", order_events.TRANSITION_EVENTS)

    def test_every_hooked_name_is_a_member_of_the_audit_vocabulary(self):
        vocabulary = set(AuditEvent.EventType)
        for transition, event_name in order_events.TRANSITION_EVENTS.items():
            with self.subTest(transition=transition):
                self.assertIn(event_name, vocabulary)
                # A bare string literal compares equal to a member, so membership alone cannot tell the fixed
                # code from the broken one; the identity check can.
                self.assertIsInstance(event_name, AuditEvent.EventType)

    def test_a_name_outside_the_vocabulary_would_not_resolve(self):
        """The control that proves the pin above can fail: a registry key that resolves everything pins nothing."""
        self.assertNotIn("order.shipped_via_telepathy", set(AuditEvent.EventType))
        self.assertIsNone(
            notifications._EVENT_HANDLERS.get("order.shipped_via_telepathy")
        )

    def test_a_handler_is_registered_for_every_lifecycle_name(self):
        """Issue #110: every hooked transition must dispatch to a handler
        so its enqueue writes an outbox row (see also the mechanical
        AST completeness pin in tests.test_notification_transition_handlers)."""
        for transition, event_name in order_events.TRANSITION_EVENTS.items():
            with self.subTest(transition=transition):
                self.assertIsNotNone(notifications._EVENT_HANDLERS.get(event_name))
                self.assertNotIn(event_name, notifications.events_without_handler())
        self.assertNotIn(
            AuditEvent.EventType.ORDER_PAID,
            notifications.events_without_handler(),
        )


@tag("orders")
class ReservationLifecycleTests(OrderTestBase):
    """checkout mints one time-limited hold per line; verify converts active holds behind the locked sufficiency re-check; every failed/cancelled path releases them."""

    def _checkout_and_pay(self, order_id="order_RESV001", **checkout_overrides):
        """Mirror of VerifyPaymentTests._prepare_paid_setup: a real checkout (so holds are minted), a payment intent, and the verify payload."""
        client_mock = self.razorpay_mock(order_id=order_id)
        order = self.create_order(**checkout_overrides)
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_RESV001",
            "razorpay_signature": "sig",
        }
        return client_mock, order, payload

    def test_checkout_mints_one_active_hold_per_line_with_env_ttl(self):
        """Checkout leaves one active, owner-bound hold per order line, sized to the line and expiring on the env-driven TTL."""
        self.product2 = self.make_product(name="Oud Royale", price="700.00", stock=5)
        self.seed_session_cart([(self.product2, 1)])
        with override_settings(RESERVATION_TTL=120):
            before = timezone.now()
            res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])

        holds = {hold.product_id: hold for hold in order.stock_reservations.all()}
        self.assertEqual(len(holds), 2)
        for item in order.items.all():
            hold = holds[item.product_id]
            self.assertEqual(hold.quantity, item.quantity)
            self.assertEqual(hold.owner_id, self.buyer.pk)
            self.assertEqual(hold.order_id, order.id)
            self.assertEqual(hold.status, StockReservation.Status.ACTIVE)
            self.assertGreater(hold.expires_at, before + timedelta(seconds=110))
            self.assertLessEqual(
                hold.expires_at, timezone.now() + timedelta(seconds=121)
            )

    def test_replayed_checkout_collapses_without_touching_the_hold(self):
        """The dedup reuse path returns the original order before the mint runs, so a retried checkout re-targets the existing hold without creating a second (order, product) row."""
        first = self.checkout(idempotency_key="replayed-hold-checkout")
        self.assertEqual(first.status_code, 201, first.data)
        second = self.checkout(idempotency_key="replayed-hold-checkout")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["id"], first.data["id"])

        order = Order.objects.get(id=first.data["id"])
        holds = order.stock_reservations.all()
        self.assertEqual(holds.count(), 1)
        self.assertEqual(holds.get().status, StockReservation.Status.ACTIVE)

    def test_mint_retargets_the_existing_hold_on_a_lost_unique_race(self):
        """The (order, product) unique constraint is the concurrency authority: the mint's IntegrityError fallback re-targets the surviving hold with the retried size and a fresh TTL."""
        order = self.create_order()
        hold = order.stock_reservations.get()
        # Simulate the stale survivor of a lost race: wrong size, lapsed TTL, released by an earlier
        # abandoned attempt.
        StockReservation.objects.filter(pk=hold.pk).update(
            quantity=99,
            status=StockReservation.Status.RELEASED,
            expires_at=timezone.now() + timedelta(seconds=1),
        )
        # Re-run the view's mint for the same order; the duplicate create hits the real constraint and
        # the fallback fires.
        _mint_order_reservations(
            order, order.items.select_related("product").all(), self.buyer
        )
        hold.refresh_from_db()
        self.assertEqual(order.stock_reservations.count(), 1)
        self.assertEqual(hold.quantity, 2)
        self.assertEqual(hold.status, StockReservation.Status.ACTIVE)
        self.assertGreater(hold.expires_at, timezone.now() + timedelta(seconds=800))

    def test_mint_retargets_the_surviving_holds_variant(self):
        """The survivor is keyed (order, product): a stale hold on another
        variant is re-targeted, never a DoesNotExist 500."""
        order = self.create_order()
        hold = order.stock_reservations.get()
        line = order.items.get()
        StockReservation.objects.filter(pk=hold.pk).update(variant=None)
        _mint_order_reservations(
            order, order.items.select_related("product").all(), self.buyer
        )
        hold.refresh_from_db()
        self.assertEqual(order.stock_reservations.count(), 1)
        self.assertEqual(hold.variant_id, line.variant_id)
        self.assertEqual(hold.status, StockReservation.Status.ACTIVE)

    def test_verify_converts_active_holds_into_committed_sales(self):
        """Confirmation converts the holds; the decrement and its SALE ledger row stay the stock authority, and a replayed verify cannot convert twice."""
        _, order, payload = self._checkout_and_pay()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)

        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, StockReservation.Status.CONVERTED)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertTrue(
            StockMovement.objects.filter(
                product=self.product,
                delta=-2,
                reason=StockMovement.Reason.SALE,
                note=f"Order #{order.id}",
            ).exists()
        )
        replay = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(replay.status_code, 400, replay.data)
        self.assertEqual(
            order.stock_reservations.filter(
                status=StockReservation.Status.CONVERTED
            ).count(),
            1,
        )

    def test_verify_converts_a_lapsed_hold_ttl_never_gates_the_sale(self):
        """Expiry is the reconciler's concern, never a conversion gate: the locked sufficiency re-check is the only availability authority for a captured payment."""
        _, order, payload = self._checkout_and_pay()
        order.stock_reservations.update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.CONVERTED,
        )

    def test_late_capture_after_hold_expiry_cannot_take_another_orders_hold(self):
        """A late callback for a lapsed hold must not steal the unit another
        checkout has since reserved; the capture writer is the backstop."""
        Product.objects.filter(pk=self.product.pk).update(stock=2)
        self.product.variants.update(stock=2)
        first = self.create_order()
        StockReservation.objects.filter(order=first).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        self.make_user("other")
        client = self.fresh_client()
        self.api_login("other", client=client)
        self.seed_session_cart([(self.product, 2)], client=client)
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="late-capture-second-checkout",
        )
        self.assertEqual(res.status_code, 201, res.data)
        second = Order.objects.get(id=res.data["id"])

        Order.objects.filter(pk=first.pk).update(razorpay_order_id="order_LATE_A")
        Order.objects.filter(pk=second.pk).update(razorpay_order_id="order_LATE_B")
        late_client = self.razorpay_mock()

        def _late_fetch(payment_id, timeout=None):
            bound, gateway_id = (
                (first, "order_LATE_A")
                if payment_id == "pay_LATE_A"
                else (second, "order_LATE_B")
            )
            return {
                "id": payment_id,
                "order_id": gateway_id,
                "amount": to_minor_units(bound.total_amount, bound.currency),
                "currency": bound.currency,
                "status": "captured",
            }

        late_client.payment.fetch.side_effect = _late_fetch

        late = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": first.id,
                "razorpay_order_id": "order_LATE_A",
                "razorpay_payment_id": "pay_LATE_A",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(late.status_code, 409, late.data)
        self.assertEqual(
            first.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.assertEqual(
            second.stock_reservations.get().status,
            StockReservation.Status.ACTIVE,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 2)

        captured = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": second.id,
                "razorpay_order_id": "order_LATE_B",
                "razorpay_payment_id": "pay_LATE_B",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(captured.status_code, 200, captured.data)
        self.assertEqual(
            second.stock_reservations.get().status,
            StockReservation.Status.CONVERTED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 0)

    def test_verify_succeeds_for_an_order_without_holds(self):
        """Legacy compatibility: an order minted before the reservation model verifies exactly as before -- the conversion filter simply matches nothing."""
        _, order, payload = self._checkout_and_pay()
        order.stock_reservations.all().delete()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)

    def test_failed_verify_releases_holds_and_the_retry_rechecks_cleanly(self):
        """The failure marks the payment failed AND releases the holds in the same transaction; the retry then re-checks stock cleanly, and the released hold is never converted."""
        client_mock, order, payload = self._checkout_and_pay()
        self.razorpay_fail_signature(client_mock)

        first = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(first.status_code, 400, first.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "failed")
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 10)

        self.razorpay_mock(order_id=order.razorpay_order_id)
        second = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(second.status_code, 200, second.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)

    def test_stock_conflict_verify_releases_holds_and_retry_rechecks(self):
        """The oversell race's loser: the 409 backstop releases the loser's
        holds and binds the capture held (#86), so a retry after restock is
        already-processed (400), not a second sale of captured money."""
        _, order, payload = self._checkout_and_pay()
        Product.objects.filter(pk=self.product.pk).update(stock=1)
        self.product.variants.update(stock=1)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["error"],
            "An item is no longer available in the requested quantity",
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        Product.objects.filter(pk=self.product.pk).update(stock=10)
        self.product.variants.update(stock=10)

        retry = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        # #86: the first refusal bound the capture held, so the restocked
        # retry is already-processed; stock is untouched (no second sale).
        self.assertEqual(retry.status_code, 400, retry.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RESV001")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def _twin_line_stock_race_setup(self):
        """Reach payment.py's except StockUnavailable handler: the customer-facing backstop compares stock per EACH line while commit_order_sale compares the SUM per product, so a single-line order never raises."""
        _, order, payload = self._checkout_and_pay()
        _attach_order_item(order, self.product, 2)
        Product.objects.filter(pk=self.product.pk).update(stock=3)
        self.product.variants.update(stock=3)
        return order, payload

    def test_stock_unavailable_handler_answers_the_wire_envelope(self):
        """The handler's 409 in the uniform error envelope, and the audit row carries the SUMMED demand -- requested=4 proves it came from the service's conflict, not the per-line backstop."""
        order, payload = self._twin_line_stock_race_setup()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.content,
            b'{"error":"An item is no longer available in the requested quantity",'
            b'"code":"conflict","details":{}}',
        )
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(event.order_id, order.id)
        self.assertEqual(event.detail["product_id"], self.product.pk)
        self.assertEqual(event.detail["requested"], 4)
        self.assertEqual(event.detail["available"], 3)

    def test_stock_unavailable_handler_half_applies_nothing_and_releases_holds(
        self,
    ):
        """commit_order_sale raises BEFORE its first mutation; the handler audits, binds the capture held (#86) and releases the holds, so no sale lands but the money is refundable."""
        order, payload = self._twin_line_stock_race_setup()
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, StockReservation.Status.ACTIVE)
        movements_before = StockMovement.objects.count()
        transitions_before = OrderStatusEvent.objects.filter(order=order).count()

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 409, res.data)
        # No half-applied sale: stock keeps the degraded value and the movement ledger gains no row.
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 3)
        self.assertEqual(StockMovement.objects.count(), movements_before)
        # #86: fulfilment did not transition, but the captured money binds
        # held — captured payment dimension, bound id, paid_at stamped.
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RESV001")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=order).count(),
            transitions_before,
        )
        # The handler releases the attempt's holds, so a failed capture leaves no phantom pressure on
        # available-to-sell.
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)

    def test_stock_unavailable_handler_retry_after_restock_captures(self):
        """#86 supersedes the pre-#86 retry-captures pin: the first refusal
        bound the money held, so after restock the same payload is
        already-processed (400) and nothing sells; the hold stays released."""
        order, payload = self._twin_line_stock_race_setup()

        first = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(first.status_code, 409, first.data)

        Product.objects.filter(pk=self.product.pk).update(stock=10)
        self.product.variants.update(stock=10)

        second = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )
        self.assertEqual(second.status_code, 400, second.data)

        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RESV001")
        self.assertIsNotNone(order.paid_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )

    def test_coupon_conflict_verify_releases_holds(self):
        """A verify that fails a checkout precondition (coupon gone) is a failed checkout: the holds release, the order stays pending."""
        coupon = self.make_coupon(code="HOLD10", discount_value="10", usage_limit=1)
        _, order, payload = self._checkout_and_pay(coupon=coupon)
        Coupon.objects.filter(pk=coupon.pk).update(used_count=1)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )

    def test_admin_cancel_releases_holds(self):
        """Cancelling an unpaid order is a cancelled checkout: its holds release inside the cancel transaction and the units return to available-to-sell."""
        from django.contrib.auth.models import Group

        from common.roles import ROLE_SUPPORT

        order = self.create_order()
        support = User.objects.create_user(
            "supp", "supp@example.com", "S3cure-Passphrase!"
        )
        support.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        self.client.force_authenticate(support)

        res = self.client.post(f"/api/v1/admin/orders/{order.id}/cancel/")

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def _admin_login(self):
        if not User.objects.filter(username="resvboss").exists():
            User.objects.create_superuser(
                "resvboss", "resvboss@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username="resvboss", password="S3cure-Passphrase!")
        )

    def _change_form_post(self, order, status_value):
        return self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": status_value,
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

    def _run_admin_action(self, action, orders):
        return self.client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def test_admin_change_form_cancel_releases_holds(self):
        """The API twin cannot be the only surface that releases, or an admin cancel leaves a phantom hold burning stock until the TTL sweep."""
        # Checkout runs BEFORE the admin login: login() rotates the session key the cart is bound to, so
        # the fixture order is load-bearing.
        order = self.create_order()
        self._admin_login()

        res = self._change_form_post(order, "cancelled")

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

        replay = self._change_form_post(order, "cancelled")
        self.assertEqual(replay.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )

    def test_admin_bulk_cancel_releases_holds(self):
        """cancel_pending releases each cancelled row's active holds inside the same per-row transaction, matching the API twin."""
        order = self.create_order()
        self._admin_login()

        res = self._run_admin_action("cancel_pending", [order])

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

        replay = self._run_admin_action("cancel_pending", [order])
        self.assertEqual(replay.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(
            order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )


@tag("orders")
class CartOrderCaptureClearTests(OrderTestBase):
    # The webhook contract is recomputed here rather than imported: importing orders.tests_webhooks
    # would re-collect every one of its tests inside this module too.
    WEBHOOK_SECRET = "TESTINGONLY-WEBHOOK-SECRET-CART-CLEAR"

    def _account_cart(self):
        return self.current_cart()

    def test_checkout_links_the_cart_to_the_created_order(self):
        order = self.create_order()

        cart = self._account_cart()
        self.assertEqual(cart.order, order)
        self.assertEqual(order.cart, cart)
        # Checkout itself still does not clear: cleanup is capture's job.
        self.assertEqual(cart.items.count(), 1)

    def test_commit_order_sale_empties_the_linked_cart(self):
        order = self.create_order()
        cart = self._account_cart()
        self.assertEqual(cart.items.count(), 1)

        with self.captureOnCommitCallbacks(execute=True):
            commit_order_sale(order)

        cart.refresh_from_db()
        self.assertEqual(cart.items.count(), 0)
        self.assertEqual(cart.order, order)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)

    # Idempotent: a replayed capture no-ops at the gate and cannot re-clear -- a line added AFTER
    # the capture survives the replay.
    def test_a_replayed_capture_does_not_reclear_the_cart(self):
        order = self.create_order()
        cart = self._account_cart()
        with self.captureOnCommitCallbacks(execute=True):
            commit_order_sale(order)
        order.payment_status = "captured"
        order.save(update_fields=["payment_status"])
        extra = self.make_product(name="Post-buy Extra", price="10.00", stock=3)
        CartItem.objects.create(cart=cart, product=extra, quantity=1)

        commit_order_sale(order)

        cart.refresh_from_db()
        self.assertEqual(cart.items.count(), 1)
        self.assertEqual(cart.items.get().product, extra)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_an_order_with_no_linked_cart_captures_without_raising(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="Unlinked Buyer",
            phone="9876543210",
            address="3 Plain Street",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        self.assertFalse(Cart.objects.filter(order=order).exists())

        commit_order_sale(order)

        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertEqual(self._account_cart().items.count(), 1)

    def test_deleting_the_order_nulls_the_link_and_keeps_the_cart(self):
        order = self.create_order()
        cart = self._account_cart()

        order.delete()

        cart.refresh_from_db()
        self.assertIsNone(cart.order)
        self.assertEqual(cart.items.count(), 1)

    def test_a_webhook_capture_clears_the_cart_without_a_browser(self):
        user = self.make_user("webhook-buyer")
        product = self.make_product(name="Noir Absolu", price="500.00", stock=10)
        order = Order.objects.create(
            user=user,
            full_name="Webhook Buyer",
            phone="9876500000",
            address="9 Gateway Road",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
            razorpay_order_id="order_CARTCLEAR",
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        cart = Cart.objects.create(session_id="session-webhook-cart-clear")
        CartItem.objects.create(cart=cart, product=product, quantity=2)
        cart.order = order
        cart.save(update_fields=["order"])

        body = {
            "entity": "event",
            "account_id": "acc_TEST",
            "event": "payment.captured",
            "contains": ["payment"],
            "payload": {
                "payment": {
                    "entity": {
                        "entity": "payment",
                        "id": "pay_CARTCLEAR",
                        "amount": 100000,
                        "currency": "INR",
                        "order_id": "order_CARTCLEAR",
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }
        payload = json.dumps(body).encode("utf-8")
        signature = hmac.new(
            self.WEBHOOK_SECRET.encode("utf-8"), payload, hashlib.sha256
        ).hexdigest()

        with override_settings(RAZORPAY_WEBHOOK_SECRET=self.WEBHOOK_SECRET):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    "/api/v1/webhooks/razorpay/",
                    data=payload,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_EVENT_ID="evt_CARTCLEAR",
                    HTTP_X_RAZORPAY_SIGNATURE=signature,
                )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        cart.refresh_from_db()
        self.assertEqual(cart.items.count(), 0)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_CARTCLEAR").outcome,
            PaymentEvent.Outcome.APPLIED,
        )

    def test_guest_checkout_links_the_cart_to_the_guest_order_and_capture_clears_it(
        self,
    ):
        # [T-20261120-004] Same link-and-clear contract as the account path,
        # with a guest order as the owner instead of a user row.
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)

        res = guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email="guest@example.com"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="guest-cart-link-checkout",
        )

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertIsNone(order.user_id)
        self.assertEqual(order.guest_email, "guest@example.com")
        cart = Cart.objects.get(session_id=guest.session.session_key)
        self.assertEqual(cart.order, order)
        self.assertEqual(order.cart, cart)
        # Checkout still does not clear: cleanup is capture's job.
        self.assertEqual(cart.items.count(), 1)

        with self.captureOnCommitCallbacks(execute=True):
            commit_order_sale(order)

        cart.refresh_from_db()
        self.assertEqual(cart.items.count(), 0)
        self.assertEqual(cart.order, order)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 9)


@tag("orders")
class ProductFreeShippingCheckoutTests(ApiTestCase):
    """The flag waives the delivery CHARGE, never the service: the quote still runs so an unserviceable destination is still refused, and the quoted method is retained."""

    def setUp(self):
        self.buyer = self.make_user("flagbuyer")
        _, token = self.api_login("flagbuyer")
        self.assertTrue(token)
        self.flagged = self.make_product(
            name="Complimentary Oud",
            price="250.00",
            stock=10,
            category="Oriental",
            free_shipping=True,
        )
        self.charged = self.make_product(
            name="Charged Rose", price="500.00", stock=10, category="Floral"
        )
        self.standard = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(method=self.standard, amount=Decimal("49.00"))
        self.freeship = self.make_coupon(
            code="FREESHIP", discount_type="free_shipping", discount_value="0"
        )

    def test_any_qualifying_line_zeroes_the_delivery_charge(self):
        self.seed_session_cart([(self.charged, 1), (self.flagged, 2)])

        res = self.checkout(shipping_method="standard")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.shipping_amount, Decimal("0.00"))
        self.assertEqual(res.data["shipping_amount"], "0.00")
        self.assertEqual(order.total_amount, Decimal("1000.00"))
        self.assertEqual(order.shipping_method, self.standard)
        self.assertEqual(order.shipping_method_code, "standard")
        trail = AuditEvent.objects.get(
            order=order, event_type=AuditEvent.EventType.ORDER_CREATED
        )
        self.assertEqual(trail.detail["shipping_amount"], "0.00")
        self.assertEqual(trail.detail["shipping_method"], "standard")

    def test_a_cart_with_no_qualifying_line_is_still_charged(self):
        self.seed_session_cart([(self.charged, 2)])

        res = self.checkout(shipping_method="standard")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.shipping_amount, Decimal("49.00"))
        self.assertEqual(order.total_amount, Decimal("1049.00"))
        self.assertEqual(order.shipping_method, self.standard)

    def test_free_shipping_coupon_and_product_flag_converge_on_one_zero(self):
        self.seed_session_cart([(self.flagged, 2)])

        res = self.checkout(shipping_method="standard", coupon_code="FREESHIP")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.coupon, self.freeship)
        self.assertEqual(order.shipping_amount, Decimal("0.00"))
        self.assertEqual(order.discount_amount, Decimal("0.00"))
        self.assertEqual(order.total_amount, Decimal("500.00"))
        self.assertEqual(order.shipping_method, self.standard)
        self.assertEqual(order.shipping_method_code, "standard")

    def test_unserviceable_destination_is_still_refused(self):
        # The flag waives the charge, not the serviceability rule: a rate that does not serve the
        # destination below still refuses.
        ShippingRate.objects.all().delete()
        ShippingRate.objects.create(
            method=self.standard, amount=Decimal("49.00"), region="Delhi"
        )
        self.seed_session_cart([(self.flagged, 1)])

        res = self.checkout(
            shipping_method="standard", state="Kerala", pincode="682001"
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Shipping is not available", res.data["error"])
        self.assertFalse(Order.objects.filter(user=self.buyer).exists())


@tag("orders")
class CouponUsageReservationTests(OrderTestBase):
    """The last usage slot is reserved by the order that holds it, before capture."""

    def _separate_buyer(self, username):
        user = self.make_user(username)
        client = self.fresh_client()
        self.api_login(username, client=client)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=self.product, quantity=2)
        return user, client

    def _capture(self, client, order, payment_id):
        paid = client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(paid.status_code, 200, paid.data)
        order.refresh_from_db()
        verified = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        order.refresh_from_db()

    def test_two_checkouts_on_the_last_slot_leave_one_discounted_order(self):
        coupon = self.make_coupon(code="ONCE", discount_value="10", usage_limit=1)
        winner = self.create_order(coupon=coupon)

        loser, loser_client = self._separate_buyer("coupon-loser")
        second = loser_client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-once",
        )
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(
            second.data["error"], "This coupon has reached its usage limit"
        )
        self.assertFalse(Order.objects.filter(user=loser).exists())

        self.razorpay_mock(order_id="order_ONCE")
        self._capture(self.client, winner, "pay_ONCE")

        coupon.refresh_from_db()
        self.assertEqual(winner.discount_amount, Decimal("100.00"))
        self.assertEqual(winner.status, "confirmed")
        self.assertEqual(winner.payment_status, "captured")
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)
        self.assertEqual(coupon.used_count, 1)
        self.assertLessEqual(coupon.used_count, coupon.usage_limit)

    def test_an_abandoned_pending_hold_frees_the_slot_after_the_ttl(self):
        """A pending order holds its coupon slot only for the reservation
        window; once it lapses the slot is available without admin action."""
        coupon = self.make_coupon(code="STALE", discount_value="10", usage_limit=1)
        abandoned = self.create_order(coupon=coupon)
        Order.objects.filter(pk=abandoned.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )

        _buyer, client = self._separate_buyer("coupon-after-ttl")
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="STALE"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-stale",
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 2)

    def test_a_captured_order_keeps_the_coupon_used_after_the_hold_window(self):
        """The hold is a pending-order concept: used_count is the capture
        record, so an old captured order still exhausts a limit of one."""
        coupon = self.make_coupon(code="OLDCAP", discount_value="10", usage_limit=1)
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_OLDCAP")
        self._capture(self.client, order, "pay_OLDCAP")
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )

        _buyer, client = self._separate_buyer("coupon-old-capture")
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="OLDCAP"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-oldcap",
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "This coupon has reached its usage limit")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_an_expired_hold_cannot_take_a_valid_holds_slot_via_the_callback(self):
        coupon = self.make_coupon(code="CBEXP", discount_value="10", usage_limit=1)
        expired = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_CBEXP")
        paid = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": expired.id}, format="json"
        )
        self.assertEqual(paid.status_code, 200, paid.data)
        expired.refresh_from_db()

        # The intent was minted while the hold was live; by the time the
        # customer returns, the hold has lapsed and another checkout took
        # the slot, so the verify pre-check must refuse it.
        Order.objects.filter(pk=expired.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        _buyer, client = self._separate_buyer("callback-valid")
        admitted = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="CBEXP"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-cbexp",
        )
        self.assertEqual(admitted.status_code, 201, admitted.data)

        verified = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": expired.id,
                "razorpay_order_id": expired.razorpay_order_id,
                "razorpay_payment_id": "pay_CBEXP",
                "razorpay_signature": "sig",
            },
            format="json",
        )

        self.assertEqual(verified.status_code, 409, verified.data)
        self.assertEqual(verified.data["error"], "The coupon is no longer valid")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        expired.refresh_from_db()
        # #86: the refused capture binds held (captured dimension, bound id)
        # instead of the pre-#86 pending/unbound shape; still no sale.
        self.assertEqual(expired.payment_status, "captured")
        self.assertEqual(expired.razorpay_payment_id, "pay_CBEXP")
        self.assertEqual(
            expired.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )

    def test_an_expired_hold_cannot_start_payment_once_a_valid_hold_exists(self):
        coupon = self.make_coupon(code="PAYEXP", discount_value="10", usage_limit=1)
        expired = self.create_order(coupon=coupon)
        Order.objects.filter(pk=expired.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        _buyer, client = self._separate_buyer("pay-valid")
        admitted = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="PAYEXP"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-payexp",
        )
        self.assertEqual(admitted.status_code, 201, admitted.data)

        with mock.patch.object(razorpay, "Client") as gateway:
            res = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": expired.id}, format="json"
            )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        gateway.assert_not_called()

    def test_an_expired_hold_cannot_reuse_an_existing_payment_intent(self):
        coupon = self.make_coupon(code="PAYOLD", discount_value="10", usage_limit=1)
        order = self.create_order(coupon=coupon)
        self.razorpay_mock(order_id="order_EXISTING")
        first = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(first.status_code, 200, first.data)

        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        _buyer, client = self._separate_buyer("pay-old-valid")
        admitted = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="PAYOLD"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-payold",
        )
        self.assertEqual(admitted.status_code, 201, admitted.data)

        with mock.patch.object(razorpay, "Client") as gateway:
            res = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        gateway.assert_not_called()

    def test_an_expired_hold_can_start_payment_when_capacity_remains(self):
        coupon = self.make_coupon(code="PAYLATE", discount_value="10", usage_limit=1)
        order = self.create_order(coupon=coupon)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        self.razorpay_mock(order_id="order_LATEPAY")

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)

    def test_two_lapsed_holds_do_not_block_each_other(self):
        """A lapsed order has no reservation to defend: once both holds have
        expired, the later payer is not blocked by the earlier abandoned one."""
        coupon = self.make_coupon(code="LAPSED2", discount_value="10", usage_limit=1)
        self.create_order(coupon=coupon)
        Order.objects.filter(coupon=coupon).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        _buyer, client = self._separate_buyer("lapsed-second")
        admitted = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="LAPSED2"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-lapsed2",
        )
        self.assertEqual(admitted.status_code, 201, admitted.data)
        second = Order.objects.get(id=admitted.data["id"])
        Order.objects.filter(pk=second.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )

        self.razorpay_mock(order_id="order_LAPSED2")
        self._capture(client, second, "pay_LAPSED2")

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        second.refresh_from_db()
        self.assertEqual(second.payment_status, "captured")

    def test_the_loser_is_refused_before_any_provider_intent(self):
        coupon = self.make_coupon(code="ONCE2", discount_value="10", usage_limit=1)
        self.create_order(coupon=coupon)

        loser, loser_client = self._separate_buyer("coupon-loser-2")
        with mock.patch.object(razorpay, "Client") as gateway:
            second = loser_client.post(
                "/api/v1/store/orders/checkout/",
                self.checkout_payload(coupon_code="ONCE2"),
                format="json",
                HTTP_IDEMPOTENCY_KEY="coupon-checkout-once2",
            )
            gateway.assert_not_called()

        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(
            second.data["error"], "This coupon has reached its usage limit"
        )
        self.assertFalse(Order.objects.filter(user=loser).exists())
        self.assertEqual(PaymentEvent.objects.count(), 0)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)

    def test_the_loser_never_produces_an_over_limit_audit_row(self):
        coupon = self.make_coupon(code="ONCE-AUDIT", discount_value="10", usage_limit=1)
        first = self.create_order(coupon=coupon)
        _loser, loser_client = self._separate_buyer("coupon-loser-audit")
        second = loser_client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE-AUDIT"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-checkout-once-audit",
        )
        self.assertEqual(second.status_code, 400, second.data)

        self.razorpay_mock(order_id="order_AUDIT")
        self._capture(self.client, first, "pay_AUDIT")

        coupon.refresh_from_db()
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)
        self.assertEqual(coupon.used_count, 1)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_COUPON_OVER_LIMIT
            ).exists()
        )


@tag("orders")
class CouponUsageReservationRaceTests(TransactionTestCase):
    """The same last-slot race with real threads, repeated on PostgreSQL.

    SQLite has no row locks, so there the two submissions run in sequence;
    PostgreSQL is the engine that can prove the Coupon lock serialises them.
    """

    @staticmethod
    def _checkout(client, coupon):
        return client.post(
            "/api/v1/store/orders/checkout/",
            {
                "full_name": "Race Buyer",
                "phone": "9876543210",
                "address": "12 Rose Lane",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400001",
                "coupon_code": coupon.code,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"coupon-race-{coupon.code}",
        )

    @staticmethod
    def _race_buyer(index):
        user = User.objects.create(username=f"coupon-race-{index}")
        client = APIClient()
        client.force_authenticate(user=user)
        cart = Cart.objects.create(user=user)
        return user, client, cart

    def _run_pair(self, buyers, coupon):
        if connection.vendor != "postgresql":
            return [
                (
                    response.status_code,
                    dict(response.data),
                )
                for response in (self._checkout(buyer[1], coupon) for buyer in buyers)
            ]

        barrier = threading.Barrier(len(buyers))
        results = []
        results_lock = threading.Lock()

        def attempt(buyer):
            client = buyer[1]
            try:
                barrier.wait(timeout=10)
                response = self._checkout(client, coupon)
                entry = (response.status_code, dict(response.data))
            except Exception as exc:
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with results_lock:
                results.append(entry)

        threads = [threading.Thread(target=attempt, args=(buyer,)) for buyer in buyers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent checkout thread hung",
        )
        return list(results)

    def test_a_usage_limit_of_one_never_oversells_under_concurrency(self):
        cache.clear()
        product = Product.objects.create(
            name="Race Rose",
            description="A fragrance raced by two buyers.",
            price=Decimal("500.00"),
            size=50,
            stock=1000,
            category="Floral",
        )

        for iteration in range(20):
            coupon = Coupon.objects.create(
                code=f"RACE{iteration:02d}",
                discount_type="percentage",
                discount_value=Decimal("10"),
                minimum_order_amount=Decimal("0"),
                active=True,
                valid_from=timezone.now() - timedelta(days=1),
                valid_until=timezone.now() + timedelta(days=1),
                usage_limit=1,
                used_count=0,
            )
            buyers = [
                self._race_buyer(f"{iteration}-a"),
                self._race_buyer(f"{iteration}-b"),
            ]
            for _user, _client, cart in buyers:
                CartItem.objects.create(cart=cart, product=product, quantity=2)

            results = self._run_pair(buyers, coupon)
            statuses = sorted(result[0] for result in results)
            self.assertEqual(
                statuses,
                [201, 400],
                f"iteration {iteration}: expected one order and one refusal, got {results}",
            )
            refusal = next(result[1] for result in results if result[0] == 400)
            self.assertEqual(
                refusal["error"], "This coupon has reached its usage limit"
            )
            self.assertEqual(
                Order.objects.filter(coupon=coupon).count(),
                1,
                f"iteration {iteration}: the usage limit was oversold",
            )
            coupon.refresh_from_db()
            self.assertEqual(coupon.used_count, 0)
            self.assertLessEqual(coupon.used_count, coupon.usage_limit)


@tag("orders")
class MaintenanceModeTests(OrderTestBase):
    """AUD-012: the operator maintenance flag closes every order/payment write
    door before any write, keeps read surfaces up, and is read fresh per
    request."""

    def _set_maintenance(self, active):
        # Same app-registry read as the gate: this test module sits in the
        # orders layer, which may not import ops.
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = active
        row.save()
        return row

    def test_checkout_is_refused_under_maintenance_and_writes_nothing(self):
        coupon = self.make_coupon(code="MAINT", usage_limit=1)
        self._set_maintenance(True)
        before = {
            "orders": Order.objects.count(),
            "items": OrderItem.objects.count(),
            "reservations": StockReservation.objects.count(),
            "created": AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            "stock": self.product.stock,
            "coupon_used": coupon.used_count,
        }

        res = self.checkout(coupon_code="MAINT")

        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(Order.objects.count(), before["orders"])
        self.assertEqual(OrderItem.objects.count(), before["items"])
        self.assertEqual(StockReservation.objects.count(), before["reservations"])
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            before["created"],
        )
        self.product.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(self.product.stock, before["stock"])
        self.assertEqual(coupon.used_count, before["coupon_used"])
        self.assertIsNone(Cart.objects.get(user=self.buyer).order_id)

    def test_create_payment_is_refused_under_maintenance_and_mints_no_intent(self):
        gateway = self.razorpay_mock(order_id="order_MAINT")
        order = self.create_order()
        self._set_maintenance(True)

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 503, res.data)
        gateway.order.create.assert_not_called()
        order.refresh_from_db()
        self.assertIsNone(order.razorpay_order_id)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).count(),
            0,
        )

    def test_anonymous_checkout_gets_the_maintenance_refusal_first(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=guest)
        self._set_maintenance(True)

        res = guest.post(
            "/api/v1/store/orders/checkout/", self.checkout_payload(), format="json"
        )

        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(
            res.data["error"],
            "The store is temporarily unavailable for maintenance.",
        )
        self.assertEqual(Order.objects.count(), 0)
        self.assertFalse(StockReservation.objects.exists())
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).exists()
        )

    def test_anonymous_payment_intent_is_refused_without_a_gateway_call(self):
        gateway = self.razorpay_mock(order_id="order_MAINT_GUEST")
        order = self.create_order()
        self._set_maintenance(True)
        guest = self.fresh_client()

        res = guest.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(
            res.data["error"],
            "The store is temporarily unavailable for maintenance.",
        )
        gateway.order.create.assert_not_called()
        order.refresh_from_db()
        self.assertIsNone(order.razorpay_order_id)

    def test_verify_payment_is_refused_under_maintenance_before_any_write(self):
        gateway = self.razorpay_mock(order_id="order_MAINT_VERIFY")
        order = self.create_order()
        intent = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(intent.status_code, 200, intent.data)
        order.refresh_from_db()
        gateway.utility.verify_payment_signature.reset_mock()
        self._set_maintenance(True)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_MAINT",
                "razorpay_signature": "sig",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 503, res.data)
        gateway.utility.verify_payment_signature.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        self.assertFalse(
            OrderStatusEvent.objects.filter(
                order=order, trigger=order_state.TRIGGER_PAYMENT_VERIFY
            ).exists()
        )
        self.assertFalse(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_VERIFIED,
            ).exists()
        )

    def test_maintenance_keeps_health_and_catalogue_reads_up(self):
        self._set_maintenance(True)

        health = self.client.get("/health/")
        self.assertEqual(health.status_code, 200, health.content)
        catalogue = self.client.get("/api/v1/store/products/")
        self.assertEqual(catalogue.status_code, 200, catalogue.content)
        self.assertIn(
            "Rose Aurum",
            [row["name"] for row in catalogue.json()["results"]],
        )

        refused = self.checkout()
        self.assertEqual(refused.status_code, 503, refused.data)

    def test_clearing_the_flag_restores_checkout_without_a_restart(self):
        self._set_maintenance(True)
        refused = self.checkout()
        self.assertEqual(refused.status_code, 503, refused.data)
        self.assertEqual(Order.objects.count(), 0)

        self._set_maintenance(False)
        allowed = self.checkout()
        self.assertEqual(allowed.status_code, 201, allowed.data)
        self.assertEqual(Order.objects.count(), 1)

    def test_the_refusal_is_byte_stable_across_callers_and_inputs(self):
        self.razorpay_mock(order_id="order_MAINT_STABLE")
        order = self.create_order()
        other = self.make_user("maintenance-other")
        other_client = self.fresh_client()
        self.api_login("maintenance-other", client=other_client)
        Cart.objects.create(user=other)
        guest_client = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest_client)
        self._set_maintenance(True)

        responses = (
            self.client.post(
                "/api/v1/store/orders/checkout/", self.checkout_payload(), format="json"
            ),
            other_client.post(
                "/api/v1/store/orders/checkout/",
                self.checkout_payload(full_name="Other Person", pincode="999999"),
                format="json",
            ),
            guest_client.post(
                "/api/v1/store/orders/checkout/", self.checkout_payload(), format="json"
            ),
            self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            ),
            self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": 999999}, format="json"
            ),
        )

        expected = (
            b'{"error":"The store is temporarily unavailable for maintenance.",'
            b'"code":"unavailable","details":{}}'
        )
        for response in responses:
            self.assertEqual(response.status_code, 503, response.content)
            self.assertEqual(response.content, expected)
        self.assertNotIn(b"maintenance_mode", responses[0].content)
        self.assertNotIn(b"SiteSettings", responses[0].content)
