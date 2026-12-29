"""Regression pins for the #129 orders-side security review.

Each test drives the public seam the finding names. The suite is additive:
no existing assertion is removed here, and the legacy single-variant and
happy-path payment contracts stay covered by their own suites.
"""

import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, override_settings, tag
from django.utils import timezone
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle

from cart.models import CartItem
from common.models import AuditEvent
from common.testing import ApiTestCase
from orders.access import guest_token, owns_order
from orders.checkout import coupons as checkout_coupons
from orders.checkout import pricing as checkout_pricing
from orders.checkout import replay as checkout_replay
from orders.models import Coupon, Order, OrderItem, PaymentEvent
from products.models import Product, StockReservation

GUEST_EMAIL = "review-guest@example.com"
WEBHOOK_URL = "/api/v1/webhooks/razorpay/"
WEBHOOK_SECRET = "TESTINGONLY-WEBHOOK-SECRET-DO-NOT-USE"


@tag("orders")
class ReviewGuestCredentialTests(ApiTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def request_with_token(self, token):
        request = self.factory.get("/", HTTP_X_GUEST_ORDER_TOKEN=token)
        request.user = AnonymousUser()
        return request

    def test_non_ascii_and_over_width_tokens_are_rejected_safely(self):
        # The boundary is part of the contract: a 64-char ASCII token is a
        # valid shape, 65 is not, and a non-ASCII value never reaches
        # compare_digest's ASCII-only path.
        self.assertEqual(guest_token(self.request_with_token("x" * 64)), "x" * 64)
        self.assertEqual(guest_token(self.request_with_token("x" * 65)), "")
        self.assertEqual(guest_token(self.request_with_token("tök")), "")

        stored = Order(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="tök-legacy",
        )
        self.assertFalse(owns_order(self.request_with_token("tök-legacy"), stored))

        account = Order(user_id=123, guest_token="stolen")
        self.assertFalse(owns_order(self.request_with_token("stolen"), account))

        # The account fast-path must be True for a real account caller, while
        # a guest proof needs the token, cart binding, or session list.
        request = self.request_with_token("")
        request.session = {}
        self.assertTrue(
            checkout_replay._guest_replay_proof(object(), request, account, None)
        )
        guest = Order(id=1, user=None, guest_token="guest-token")
        self.assertFalse(
            checkout_replay._guest_replay_proof(None, request, guest, None)
        )
        other_cart = SimpleNamespace(order_id=2)
        self.assertFalse(
            checkout_replay._guest_replay_proof(None, request, guest, other_cart)
        )


@tag("orders")
class ReviewDerivedPriceTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("review-price-buyer")
        self.api_login("review-price-buyer")

    def test_checkout_charges_the_public_minimum_active_variant_price(self):
        product = self.make_product(name="Review Matrix", price="30.00", stock=10)
        small = self.make_variant(product=product, name="Small", price="10.00", stock=5)
        self.make_variant(product=product, name="Large", price="20.00", stock=1)
        # Product-only edit: the multi-variant rows stay the authority.
        Product.objects.filter(pk=product.pk).update(price=Decimal("99.00"))
        # Post-flip the line names the minimum-priced variant explicitly
        # (a product-only legacy line on a multi-variant product is
        # ambiguous); its own price is the displayed minimum.
        self.client.get("/api/v1/store/cart/")
        res = self.client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "variant_id": small.id, "quantity": 2},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)

        res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        item = order.items.get()
        self.assertEqual(item.price, Decimal("10.00"))
        self.assertEqual(item.subtotal, Decimal("20.00"))
        self.assertEqual(order.total_amount, Decimal("20.00"))

    def test_checkout_snapshot_keeps_the_scanned_price_when_it_changes_mid_checkout(
        self,
    ):
        # task: T-20261210-006 — the variant price moves after the subtotal
        # scan (the _price_delivery stage is the seam between scan and
        # snapshot); the saved line must keep the scanned price the total
        # was charged at, not the new catalogue price.
        product = self.make_product(
            name="Review Mid Checkout Price", price="100.00", stock=10
        )
        self.seed_session_cart([(product, 1)])
        original_price_delivery = checkout_pricing._price_delivery

        def price_delivery_changing_variant(*args, **kwargs):
            variant = product.variants.first()
            variant.price = Decimal("120.00")
            variant.save(update_fields=["price"])
            return original_price_delivery(*args, **kwargs)

        with patch.object(
            checkout_pricing, "_price_delivery", price_delivery_changing_variant
        ):
            res = self.checkout()

        self.assertEqual(res.status_code, 201, res.data)
        variant = product.variants.first()
        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("120.00"))
        order = Order.objects.get(id=res.data["id"])
        item = order.items.get()
        self.assertEqual(item.price, Decimal("100.00"))
        self.assertEqual(item.subtotal, Decimal("100.00"))
        self.assertEqual(order.total_amount, Decimal("100.00"))


@tag("orders")
class ReviewCouponSubtotalBoundaryTests(ApiTestCase):
    """The shared coupon gate prices the public variant minimum exactly."""

    def setUp(self):
        self.product = self.make_product(
            name="Review Coupon Boundary", price="99.00", stock=10
        )
        self.make_variant(
            product=self.product,
            name="Boundary Price",
            price="10.00",
            stock=10,
        )
        # Make the legacy column disagree with the public variant-derived
        # price so the base implementation cannot satisfy these pins.
        Product.objects.filter(pk=self.product.pk).update(price=Decimal("99.00"))

    def validate(self, coupon, cart):
        return checkout_coupons.validate_redeemable_coupon(coupon.code, cart)

    def test_coupon_minimum_accepts_equality_and_rejects_a_shortfall(self):
        self.seed_session_cart([(self.product, 2)])
        cart = self.current_cart()
        at_minimum = self.make_coupon(
            code="REVIEW-EXACT-20", minimum_order_amount="20.00"
        )
        coupon, subtotal, rejection = self.validate(at_minimum, cart)

        self.assertIsNone(rejection)
        self.assertEqual(coupon, at_minimum)
        self.assertEqual(subtotal, Decimal("20.00"))

        below_minimum = self.make_coupon(
            code="REVIEW-MIN-20-01", minimum_order_amount="20.01"
        )
        coupon, subtotal, rejection = self.validate(below_minimum, cart)

        self.assertIsNone(coupon)
        self.assertIsNone(subtotal)
        self.assertIsNotNone(rejection)

    def test_coupon_subtotal_multiplies_public_price_by_quantity(self):
        coupon = self.make_coupon(code="REVIEW-QTY-3", minimum_order_amount="30.00")
        self.seed_session_cart([(self.product, 3)])

        resolved, subtotal, rejection = self.validate(coupon, self.current_cart())

        self.assertIsNone(rejection)
        self.assertEqual(resolved, coupon)
        self.assertEqual(subtotal, Decimal("30.00"))


@tag("orders")
class ReviewVariantGateTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("review-variant-buyer")
        self.api_login("review-variant-buyer")
        self.product = self.make_product(name="Review Variant", price="10.00", stock=5)

    def test_a_retired_selected_variant_is_refused_like_a_delisted_product(self):
        retired = self.make_variant(
            product=self.product, name="Retired", price="12.00", is_active=False
        )
        self.seed_session_cart([(self.product, 1)])
        CartItem.objects.filter(cart__user=self.buyer).update(variant=retired)

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("No longer available for purchase", res.data["error"])
        self.assertFalse(Order.objects.exists())

    def test_a_single_variant_product_is_refused_when_its_variant_is_retired(self):
        self.update_variants(self.product, is_active=False)
        # Seed the line directly: the cart gate now reads active-variant
        # stock, so the API add itself would (correctly) refuse first.
        self.seed_session_cart([])
        from cart.models import CartItem

        CartItem.objects.create(
            cart=self.current_cart(), product=self.product, quantity=1
        )

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("No longer available for purchase", res.data["error"])
        self.assertFalse(Order.objects.exists())


@tag("orders")
class ReviewGuestReplayProofTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Review Guest", price="50.00", stock=5)
        self.guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=self.guest)

    def post(self, client, key=None, token=None, email=GUEST_EMAIL):
        headers = {}
        if key is not None:
            headers["HTTP_IDEMPOTENCY_KEY"] = key
        if token is not None:
            headers["HTTP_X_GUEST_ORDER_TOKEN"] = token
        return client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=email),
            format="json",
            **headers,
        )

    def place(self, client=None, key=None):
        res = self.post(client or self.guest, key=key)
        self.assertEqual(res.status_code, 201, res.data)
        return res

    def second_session(self):
        client = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=client)
        return client

    def _seed_keyless_candidate(self, client, product, quantity=1):
        """A legacy (pre-#122 C3) keyless pending guest order, seeded directly.

        The HTTP entry now refuses keyless checkouts, so the candidate is
        built as a direct ORM caller would, with the placing cart linked
        as that session's proof.
        """
        from products.models import ProductVariant

        payload = self.checkout_payload(guest_email=GUEST_EMAIL)
        candidate = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="review-legacy-token",
            full_name=payload["full_name"],
            phone=payload["phone"],
            address=payload["address"],
            city=payload["city"],
            state=payload["state"],
            pincode=payload["pincode"],
            total_amount=product.price * quantity,
        )
        OrderItem.objects.create(
            order=candidate,
            product=product,
            product_name=product.name,
            variant=ProductVariant.objects.get(product=product),
            price=product.price,
            quantity=quantity,
            subtotal=product.price * quantity,
        )
        cart = self.current_cart(client)
        cart.order = candidate
        cart.save(update_fields=["order"])
        return candidate

    def test_a_keyless_cross_session_replay_discloses_nothing(self):
        candidate = self._seed_keyless_candidate(self.guest, self.product)

        replay = self.post(self.second_session())

        # #122 C3: refused at the HTTP entry now, before any disclosure.
        self.assertEqual(replay.status_code, 400, replay.data)
        self.assertEqual(replay.data["error"], "Idempotency-Key header is required")
        self.assertNotIn("id", replay.data)
        self.assertNotIn(candidate.guest_token, replay.content.decode())
        self.assertNotIn("full_name", replay.content.decode())
        self.assertEqual(Order.objects.count(), 1)

        # The browser that placed the order still has the equivalent proof:
        # a keyed same-session replay adopts the legacy candidate.
        same_session = self.post(self.guest, key="review-keyless-adopt")
        self.assertEqual(same_session.status_code, 200, same_session.data)
        self.assertEqual(same_session.data["id"], candidate.id)
        candidate.refresh_from_db()
        self.assertEqual(candidate.idempotency_key, "review-keyless-adopt")

    def test_a_keyed_cross_session_replay_discloses_nothing(self):
        first = self.place(key="review-key-001")

        replay = self.post(self.second_session(), key="review-key-001")

        self.assertEqual(replay.status_code, 404, replay.data)
        self.assertNotIn("id", replay.data)
        self.assertNotIn(first.data["guest_token"], replay.content.decode())
        self.assertEqual(Order.objects.count(), 1)

        # The token is the portable proof and still opens the order.
        with_token = self.post(
            self.second_session(),
            key="review-key-001",
            token=first.data["guest_token"],
        )
        self.assertEqual(with_token.status_code, 200, with_token.data)
        self.assertEqual(with_token.data["id"], first.data["id"])
        self.assertNotIn("guest_token", with_token.data)

        # The same browser can still replay an earlier order after a newer
        # checkout moved the cart binding: the session's own order list is
        # the equivalent proof.
        settled = Order.objects.get(pk=first.data["id"])
        settled.status = "confirmed"
        settled.save(update_fields=["status"])
        second = self.post(self.guest, key="review-key-second")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(second.data["id"], first.data["id"])

        earlier = self.post(self.guest, key="review-key-001")
        self.assertEqual(earlier.status_code, 200, earlier.data)
        self.assertEqual(earlier.data["id"], first.data["id"])

    def test_a_different_key_from_another_session_creates_a_new_order(self):
        # task: T-20261210-006 — a candidate bound to key A is a different
        # submission from key B, so a cross-session B mints its own order
        # instead of being refused as an unproven replay of A's order. A
        # still-keyless candidate keeps the ownership guard, so a
        # cross-session keyed replay of it stays a uniform miss.
        with self.subTest(case="different key creates a new order"):
            first = self.place(key="review-key-A01")

            second = self.post(self.second_session(), key="review-key-B02")

            self.assertEqual(second.status_code, 201, second.data)
            self.assertNotEqual(second.data["id"], first.data["id"])
            self.assertEqual(Order.objects.count(), 2)
            first_order = Order.objects.get(id=first.data["id"])
            self.assertEqual(first_order.idempotency_key, "review-key-A01")
            second_order = Order.objects.get(id=second.data["id"])
            self.assertEqual(second_order.idempotency_key, "review-key-B02")

        with self.subTest(case="keyless candidate still needs ownership proof"):
            product = self.make_product(
                name="Review Keyless Guard", price="50.00", stock=5
            )
            first_client = self.fresh_client()
            self.seed_session_cart([(product, 1)], client=first_client)
            candidate = self._seed_keyless_candidate(first_client, product)

            second_client = self.fresh_client()
            self.seed_session_cart([(product, 1)], client=second_client)
            replay = second_client.post(
                "/api/v1/store/orders/checkout/",
                self.checkout_payload(guest_email=GUEST_EMAIL),
                format="json",
                HTTP_IDEMPOTENCY_KEY="review-key-guard",
            )

            self.assertEqual(replay.status_code, 404, replay.data)
            candidate.refresh_from_db()
            self.assertIsNone(candidate.idempotency_key)

    def test_a_keyless_cross_session_keyed_replay_does_not_bind_the_order(self):
        candidate = self._seed_keyless_candidate(self.guest, self.product)

        replay = self.post(self.second_session(), key="review-adopt-cross")

        self.assertEqual(replay.status_code, 404, replay.data)
        candidate.refresh_from_db()
        self.assertIsNone(candidate.idempotency_key)


@tag("orders")
class ReviewKeyAdoptionTests(ApiTestCase):
    def test_a_stale_keyless_candidate_cannot_overwrite_the_first_binding(self):
        from products.models import ProductVariant

        product = self.make_product(name="Review Adoption", price="5.00", stock=2)
        client = self.fresh_client()
        self.seed_session_cart([(product, 1)], client=client)
        payload = self.checkout_payload(guest_email=GUEST_EMAIL)
        order = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="review-adoption-legacy",
            full_name=payload["full_name"],
            phone=payload["phone"],
            address=payload["address"],
            city=payload["city"],
            state=payload["state"],
            pincode=payload["pincode"],
            total_amount=product.price,
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            variant=ProductVariant.objects.get(product=product),
            price=product.price,
            quantity=1,
            subtotal=product.price,
        )
        owner = {"user__isnull": True, "guest_email": GUEST_EMAIL}
        stale_first = Order.objects.get(pk=order.pk)
        stale_second = Order.objects.get(pk=order.pk)

        # Force the race both writers loaded a keyless row before either
        # commit; the conditional UPDATE, not the in-memory check, decides.
        with patch.object(Order, "refresh_from_db", lambda self, fields=None: None):
            checkout_replay.collapse_onto_duplicate(
                stale_first, "review-adopt-1", None, owner
            )
            checkout_replay.collapse_onto_duplicate(
                stale_second, "review-adopt-2", None, owner
            )

        order.refresh_from_db()
        self.assertEqual(order.idempotency_key, "review-adopt-1")
        self.assertEqual(
            Order.objects.filter(idempotency_key="review-adopt-2").count(), 0
        )


@tag("orders")
class ReviewVerifyThrottleTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Review Throttle", price="9.00", stock=3)

    def make_guest(self):
        client = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=client)
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_IDEMPOTENCY_KEY="review-throttle-guest-checkout",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return client, Order.objects.get(id=res.data["id"]), res.data["guest_token"]

    def verify(self, client, order, token, payment_id="pay_REVIEW"):
        return client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": "sig",
            },
            format="json",
            HTTP_X_GUEST_ORDER_TOKEN=token,
        )

    def test_anonymous_verify_budget_does_not_depend_on_the_guest_token(self):
        client, order, _token = self.make_guest()
        client_mock = self.razorpay_mock(order_id="order_REVIEW_THROTTLE")
        self.razorpay_fail_signature(client_mock)
        Order.objects.filter(pk=order.pk).update(
            razorpay_order_id="order_REVIEW_THROTTLE"
        )
        order.refresh_from_db()
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["guest_verify"] = "1/min"
        rates["guest_payment"] = "100/min"

        with patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.verify(client, order, "a" * 43, payment_id="pay_ONE")
            second = self.verify(client, order, "b" * 43, payment_id="pay_TWO")
            cache.clear()

        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(second.status_code, 429, second.data)

    def test_an_unowned_guest_verify_writes_no_audit_row(self):
        client, order, _token = self.make_guest()
        self.razorpay_mock(order_id="order_REVIEW_AUDIT")
        Order.objects.filter(pk=order.pk).update(razorpay_order_id="order_REVIEW_AUDIT")
        order.refresh_from_db()

        response = self.verify(client, order, "not-the-token")

        self.assertEqual(response.status_code, 404, response.data)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND
            ).exists()
        )

    def test_a_bad_signature_with_a_random_token_writes_no_audit_row(self):
        client, order, _token = self.make_guest()
        client_mock = self.razorpay_mock(order_id="order_REVIEW_AUDIT")
        self.razorpay_fail_signature(client_mock)
        Order.objects.filter(pk=order.pk).update(razorpay_order_id="order_REVIEW_AUDIT")
        order.refresh_from_db()

        response = self.verify(client, order, "random-token")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED
            ).exists()
        )

        # The owner may still have its own failed attempt audited, including
        # when the claimed gateway id is not the order's own binding.
        owned_failure = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_NOT_THE_ORDERS",
                "razorpay_payment_id": "pay_REVIEW_OWNED",
                "razorpay_signature": "sig",
            },
            format="json",
            HTTP_X_GUEST_ORDER_TOKEN=_token,
        )
        self.assertEqual(owned_failure.status_code, 400, owned_failure.data)
        self.assertTrue(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED
            ).exists()
        )


@tag("orders")
class ReviewVerifyAmountScaleTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("review-scale-buyer")
        self.api_login("review-scale-buyer")

    def legacy_order(self, currency, total):
        product = self.make_product(name="Review Scale", price=total, stock=2)
        self.seed_session_cart([(product, 1)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        Order.objects.filter(pk=order.pk).update(
            currency=currency,
            razorpay_order_id="order_REVIEW_LEGACY",
            razorpay_order_minor_units=None,
        )
        order.refresh_from_db()
        return order

    def verify(self, order):
        return self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_REVIEW_SCALE",
                "razorpay_signature": "sig",
            },
            format="json",
        )

    def test_a_legacy_mis_scaled_intent_is_refused_like_the_webhook(self):
        self.razorpay_mock(order_id="order_REVIEW_LEGACY")
        order = self.legacy_order("KWD", "1.02")

        response = self.verify(order)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("amount", response.data["error"].lower())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)

        # The same order at the correct marker scale is still payable: the
        # gate is about scale, not a blanket legacy refusal.
        Order.objects.filter(pk=order.pk).update(razorpay_order_minor_units=1020)
        order.refresh_from_db()
        corrected = self.verify(order)
        self.assertEqual(corrected.status_code, 200, corrected.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")

        # An identified account still gets its security-audit row when the
        # claimed order does not resolve; only anonymous callers are denied
        # an audit write on a failed ownership check.
        unknown = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": 999999,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_REVIEW_UNKNOWN",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(unknown.status_code, 404, unknown.data)
        self.assertTrue(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND
            ).exists()
        )


@tag("orders")
class ReviewMalformedGuestTokenTests(ApiTestCase):
    def test_non_ascii_stored_token_is_a_uniform_miss_not_a_500(self):
        order = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="tök-legacy",
            full_name="Guest",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("1.00"),
        )
        client = self.fresh_client()
        client.raise_request_exception = False

        response = client.get(
            "/api/v1/store/orders/guest/", HTTP_X_GUEST_ORDER_TOKEN="tök-legacy"
        )
        unknown = client.get(
            "/api/v1/store/orders/guest/", HTTP_X_GUEST_ORDER_TOKEN="unknown"
        )

        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.content, unknown.content)
        self.assertFalse(Order.objects.filter(pk=order.pk, guest_token="").exists())

    def test_non_ascii_presented_token_is_a_uniform_miss(self):
        product = self.make_product(name="Review Malformed", price="5.00", stock=2)
        client = self.fresh_client()
        self.seed_session_cart([(product, 1)], client=client)
        created = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_IDEMPOTENCY_KEY="review-malformed-checkout",
        )
        self.assertEqual(created.status_code, 201, created.data)
        order = Order.objects.get(id=created.data["id"])
        client.raise_request_exception = False

        response = client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": order.id},
            format="json",
            HTTP_X_GUEST_ORDER_TOKEN="tök",
        )
        unknown = client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": 999999},
            format="json",
            HTTP_X_GUEST_ORDER_TOKEN="tök",
        )

        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.content, unknown.content)


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
@tag("orders")
class ReviewCapturedCouponHoldTests(ApiTestCase):
    def sign(self, raw_body):
        return hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()

    def deliver(self, body, event_id="evt_REVIEW_HOLD"):
        payload = json.dumps(body).encode("utf-8")
        return self.client.post(
            WEBHOOK_URL,
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_EVENT_ID=event_id,
            HTTP_X_RAZORPAY_SIGNATURE=self.sign(payload),
        )

    def test_coupon_over_limit_capture_is_recorded_as_held_not_pending(self):
        buyer = self.make_user("review-hold-buyer")
        product = self.make_product(name="Review Hold", price="100.00", stock=5)
        coupon = Coupon.objects.create(
            code="REVIEW-HOLD",
            discount_type="fixed",
            discount_value=Decimal("10.00"),
            minimum_order_amount=Decimal("0"),
            active=True,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
            usage_limit=1,
            used_count=1,
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Buyer",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("100.00"),
            coupon=coupon,
        )
        order.razorpay_order_id = "order_REVIEW_HOLD"
        order.save(update_fields=["razorpay_order_id"])
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("100.00"),
            quantity=1,
            subtotal=Decimal("100.00"),
        )
        hold = StockReservation.objects.create(
            product=product,
            order=order,
            owner=buyer,
            quantity=1,
            status=StockReservation.Status.ACTIVE,
            expires_at=StockReservation.expiry_from_now(),
        )
        body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_REVIEW_HOLD",
                        "amount": 10000,
                        "currency": "INR",
                        "status": "captured",
                        "order_id": order.razorpay_order_id,
                    }
                }
            },
        }

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_REVIEW_HOLD")
        self.assertEqual(order.status, "pending")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.razorpay_order_minor_units, 10000)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 5)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_REVIEW_HOLD").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID,
            order=order,
        )
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
