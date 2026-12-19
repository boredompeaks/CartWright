"""G1 guest-checkout creation contract (task: T-20261120-002).

Pilot phase 1 is tests-only: these pins are authored before the production
change and describe the behaviour the implementation must satisfy. The guest
token is a bearer credential, so every read surface is pinned to keep it out
of the response body.
"""

import json
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import tag
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from cart.models import Cart
from common.models import AuditEvent
from common.testing import ApiTestCase
from orders.access import GUEST_TOKEN_HEADER
from orders.admin import OrderAdmin
from orders.models import Order, OrderItem, OrderStatusEvent
from orders.serializers import OrderSerializer
from orders.state import TRIGGER_ORDER_CREATE
from products.models import StockMovement, StockReservation
from shipping.models import ShippingMethod, ShippingRate

GUEST_EMAIL = "guest@example.com"
TOKEN_HEADER = "HTTP_" + GUEST_TOKEN_HEADER.upper().replace("-", "_")


class GuestCheckoutCreationTestBase(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.standard = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(method=self.standard, amount=Decimal("49.00"))
        self.guest = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=self.guest)

    def guest_payload(self, guest_email=GUEST_EMAIL, **overrides):
        payload = self.checkout_payload(**overrides)
        if guest_email is not None:
            payload["guest_email"] = guest_email
        return payload

    def guest_post(
        self,
        client=None,
        key=None,
        guest_email=GUEST_EMAIL,
        path="/api/v1/store/orders/checkout/",
        **overrides,
    ):
        # Checkout requires a key (#122 C3); the default pins one stable
        # key per test so resubmits collapse like the storefront retry.
        headers = {"HTTP_IDEMPOTENCY_KEY": key or "guest-creation-checkout"}
        return (client or self.guest).post(
            path,
            self.guest_payload(guest_email=guest_email, **overrides),
            format="json",
            **headers,
        )

    def assert_no_checkout_rows(self):
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        self.assertEqual(OrderStatusEvent.objects.count(), 0)
        self.assertFalse(StockReservation.objects.exists())
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())

    def assert_cart_intact(self):
        cart = Cart.objects.get(session_id=self.guest.session.session_key)
        self.assertIsNone(cart.order)
        lines = list(cart.items.values_list("product_id", "quantity"))
        self.assertEqual(lines, [(self.product.id, 2)])
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)


@tag("orders")
class GuestCheckoutCreationTests(GuestCheckoutCreationTestBase):
    def test_anonymous_checkout_creates_a_payable_guest_order_with_a_one_time_token(
        self,
    ):
        res = self.guest_post()

        self.assertEqual(res.status_code, 201, res.data)
        self.assertIn("guest_token", res.data)
        token = res.data["guest_token"]
        self.assertEqual(len(token), 43)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        self.assertIsNone(res.data["user"])
        self.assertEqual(res.data["guest_email"], GUEST_EMAIL)

        order = Order.objects.get(id=res.data["id"])
        self.assertIsNone(order.user_id)
        self.assertEqual(order.guest_email, GUEST_EMAIL)
        self.assertEqual(order.guest_token, token)
        self.assertEqual(order.order_number, res.data["order_number"])
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(order.total_amount, Decimal("1049.00"))
        self.assertEqual(order.shipping_amount, Decimal("49.00"))
        self.assertEqual(order.shipping_method, self.standard)

        item = order.items.get()
        self.assertEqual(item.product, self.product)
        self.assertEqual(item.product_name, "Rose Aurum")
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.price, Decimal("500.00"))
        self.assertEqual(item.subtotal, Decimal("1000.00"))

        status_event = order.status_events.get()
        self.assertEqual(status_event.trigger, TRIGGER_ORDER_CREATE)
        self.assertIsNone(status_event.actor_id)

        reservation = order.stock_reservations.get()
        self.assertIsNone(reservation.owner_id)
        self.assertEqual(reservation.quantity, 2)
        self.assertEqual(reservation.status, StockReservation.Status.ACTIVE)

        cart = Cart.objects.get(session_id=self.guest.session.session_key)
        self.assertEqual(cart.order_id, order.id)
        self.assertEqual(
            list(cart.items.values_list("product_id", "quantity")),
            [(self.product.id, 2)],
        )

        event = AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_CREATED)
        self.assertIsNone(event.actor_id)
        detail = json.dumps(event.detail)
        self.assertNotIn(GUEST_EMAIL, detail)
        self.assertNotIn(token, detail)

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_the_v1_mirror_creates_the_same_guest_order(self):
        res = self.guest_post(path="/api/v1/store/orders/checkout/")

        self.assertEqual(res.status_code, 201, res.data)
        self.assertIn("guest_token", res.data)
        self.assertEqual(len(res.data["guest_token"]), 43)
        order = Order.objects.get()
        self.assertIsNone(order.user_id)
        self.assertEqual(order.guest_email, GUEST_EMAIL)

    def test_guest_identity_is_canonicalized_for_dedupe_across_sessions(self):
        # The task's literal " A@B.C " fixture is not a valid Django email
        # (single-letter TLD), so it is reported as a TEST_SPEC_DEFECT. The same
        # whitespace/case shape with a valid TLD pins the normalisation.
        first = self.guest_post(guest_email=" A@B.CO ")

        self.assertEqual(first.status_code, 201, first.data)
        order = Order.objects.get()
        self.assertEqual(order.guest_email, "a@b.co")

        other_session = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=other_session)
        duplicate = self.guest_post(client=other_session, guest_email="a@b.co")

        # The canonical email selects the same guest owner, but a fresh
        # session has no token or session proof, so the replay does not
        # disclose the existing order.
        self.assertEqual(duplicate.status_code, 404, duplicate.data)
        self.assertNotIn("id", duplicate.data)
        self.assertNotIn("guest_token", duplicate.data)
        self.assertNotIn("order_number", duplicate.content.decode())
        self.assertNotIn("full_name", duplicate.content.decode())
        self.assertEqual(duplicate.data["error"], "Order not found")
        self.assertEqual(Order.objects.count(), 1)

    def test_missing_invalid_and_over_length_emails_are_refused_without_writes(self):
        bad_emails = [
            ("missing", None),
            ("not-an-email", "not-an-email"),
            ("missing-domain", "guest@"),
            ("missing-local-part", "@example.com"),
            ("space-in-local-part", "a b@example.com"),
            # 255 chars: valid to Django's email validator, wider than the
            # 254-char Order.guest_email column Postgres enforces.
            ("over-length", "x" * 243 + "@example.com"),
        ]

        for label, email in bad_emails:
            with self.subTest(guest_email=label):
                res = self.guest_post(guest_email=email)

                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data.get("code"), "validation_error")
                self.assert_no_checkout_rows()
                self.assert_cart_intact()

    def test_an_invalid_guest_email_leaves_the_cart_and_coupon_untouched(self):
        coupon = self.make_coupon(code="SAVE10", discount_value="10", usage_limit=5)
        applied = self.guest.post(
            "/api/v1/store/cart/coupon/", {"code": coupon.code}, format="json"
        )
        self.assertEqual(applied.status_code, 200, applied.data)

        res = self.guest_post(guest_email="not-an-email")

        self.assertEqual(res.status_code, 400, res.data)
        cart = Cart.objects.get(session_id=self.guest.session.session_key)
        self.assertEqual(cart.coupon_id, coupon.pk)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertFalse(Order.objects.filter(coupon=coupon).exists())

    def test_an_anonymous_keyed_replay_never_reaches_an_account_order(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([(self.product, 2)])
        key = "shared-key-001"

        account_order = self.client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(account_order.status_code, 201, account_order.data)

        stolen = self.guest_post(key=key, guest_email="thief@example.com")

        self.assertEqual(stolen.status_code, 201, stolen.data)
        self.assertNotEqual(stolen.data["id"], account_order.data["id"])
        self.assertEqual(stolen.data["guest_email"], "thief@example.com")
        account = Order.objects.get(id=account_order.data["id"])
        self.assertEqual(account.user.username, "buyer")
        self.assertIsNone(account.guest_token)
        guest = Order.objects.get(id=stolen.data["id"])
        self.assertIsNone(guest.user_id)
        self.assertEqual(guest.guest_email, "thief@example.com")
        self.assertEqual(Order.objects.count(), 2)


@tag("orders")
class GuestTokenDisclosureTests(GuestCheckoutCreationTestBase):
    def assert_no_token(self, response, token):
        if hasattr(response, "data"):
            self.assertNotIn("guest_token", response.data)
        self.assertNotIn(token, response.content.decode())

    def test_the_guest_token_field_is_read_only_and_hidden_by_default(self):
        serializer = OrderSerializer()
        self.assertIn("guest_token", serializer.fields)
        self.assertIs(serializer.fields["guest_token"].read_only, True)

        created = self.guest_post()
        self.assertEqual(created.status_code, 201, created.data)
        order = Order.objects.get(id=created.data["id"])
        self.assertNotIn("guest_token", OrderSerializer(order).data)

    def test_the_guest_token_is_not_disclosed_by_any_read_surface(self):
        res = self.guest_post()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIn("guest_token", res.data)
        token = res.data["guest_token"]
        order = Order.objects.get(id=res.data["id"])

        read = self.guest.get(
            f"/api/v1/store/orders/guest/{order.order_number}/", **{TOKEN_HEADER: token}
        )
        self.assertEqual(read.status_code, 200, read.data)
        self.assert_no_token(read, token)
        self.assertNotIn("guest_token", OrderSerializer(order).data)

        staff = self.make_staff("root")
        api_client = self.fresh_client()
        api_client.force_authenticate(staff)
        listing = api_client.get("/api/v1/admin/orders/")
        detail = api_client.get(f"/api/v1/admin/orders/{order.id}/")
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assert_no_token(listing, token)
        self.assert_no_token(detail, token)

        admin_client = self.fresh_client()
        admin_client.force_login(staff)
        changelist = admin_client.get("/admin/orders/order/")
        change_form = admin_client.get(f"/admin/orders/order/{order.id}/change/")
        export = admin_client.post(
            "/admin/orders/order/",
            {"action": "export_csv", "_selected_action": [str(order.pk)]},
        )
        self.assertEqual(changelist.status_code, 200)
        self.assertEqual(change_form.status_code, 200)
        self.assertEqual(export.status_code, 200)
        self.assert_no_token(changelist, token)
        self.assert_no_token(change_form, token)
        self.assert_no_token(export, token)

    def test_an_anonymous_caller_can_still_cart_and_apply_a_coupon(self):
        coupon = self.make_coupon(code="SAVE10", discount_value="10")

        add = self.guest.post(
            "/api/v1/store/cart/",
            {"product_id": self.product.id, "quantity": 1},
            format="json",
        )
        applied = self.guest.post(
            "/api/v1/store/cart/coupon/", {"code": coupon.code}, format="json"
        )

        self.assertEqual(add.status_code, 201, add.data)
        self.assertEqual(applied.status_code, 200, applied.data)
        self.assertEqual(applied.data["coupon_code"], "SAVE10")


@tag("orders")
class GuestCheckoutCsrfTests(ApiTestCase):
    def test_a_session_cookie_guest_checkout_still_needs_csrf(self):
        product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        client = APIClient(enforce_csrf_checks=True)

        boot = client.get("/api/v1/store/cart/")
        self.assertEqual(boot.status_code, 200, boot.data)
        csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
        add = client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "quantity": 2},
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(add.status_code, 201, add.data)

        blocked = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_IDEMPOTENCY_KEY="guest-csrf-checkout",
        )
        self.assertEqual(blocked.status_code, 403, blocked.data)
        self.assertEqual(Order.objects.count(), 0)

        allowed = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
            HTTP_IDEMPOTENCY_KEY="guest-csrf-checkout",
        )
        self.assertEqual(allowed.status_code, 201, allowed.data)
        self.assertIsNone(Order.objects.get().user_id)


@tag("orders")
class GuestCheckoutThrottleTests(GuestCheckoutCreationTestBase):
    def test_guest_checkout_has_a_dedicated_budget_that_429s_after_it_is_spent(self):
        self.assertIn("checkout_guest", api_settings.DEFAULT_THROTTLE_RATES)
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["checkout_guest"] = "2/min"

        with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.guest_post()
            self.assertEqual(first.status_code, 201, first.data)

            duplicate = self.guest_post()
            self.assertEqual(duplicate.status_code, 200, duplicate.data)

            throttled = self.guest_post()

        self.assertEqual(throttled.status_code, 429, throttled.data)
        self.assertEqual(Order.objects.count(), 1)


@tag("orders")
class OrderAdminOrderNumberSearchTests(ApiTestCase):
    def test_order_admin_search_finds_an_order_by_its_order_number(self):
        order = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="search-order-guest-token",
            order_number="ORD-2026-7E57C0DE",
            full_name="Guest Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
        )

        self.assertIn("order_number", OrderAdmin.search_fields)

        admin = self.make_staff("root")
        client = self.fresh_client()
        client.force_login(admin)
        found = client.get("/admin/orders/order/", {"q": order.order_number})

        self.assertEqual(found.status_code, 200)
        # The query is echoed in the search input; the row's own full_name is
        # rendered only when the search actually matched it.
        self.assertContains(found, order.full_name)
