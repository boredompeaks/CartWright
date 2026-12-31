"""G2 guest-payment authorization contract (task: T-20261120-008).

A guest order is payable only by the holder of its one-time token; an account
order only by its account. Every ownership miss gets the same 404 body, the
token never leaves the request header, and the account path keeps paying as it
always did. Pilot phase 1 is tests-only: these pins are authored before the
production change.
"""

import json
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.core.cache import cache
from django.test import tag
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle

from common import notifications
from common.models import AuditEvent, NotificationOutbox
from common.testing import ApiTestCase
from orders.access import GUEST_TOKEN_HEADER
from orders.models import Order, PaymentEvent
from orders.serializers import OrderSerializer
from products.models import StockMovement, StockReservation
from shipping.models import ShippingMethod, ShippingRate

TOKEN_HEADER = "HTTP_" + GUEST_TOKEN_HEADER.upper().replace("-", "_")
GUEST_EMAIL = "guest-payment@example.com"
SECOND_GUEST_EMAIL = "second-guest@example.com"


class GuestPaymentTestBase(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.standard = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(method=self.standard, amount=Decimal("49.00"))

    def make_guest_order(self, email=GUEST_EMAIL, quantity=2):
        """A real guest checkout: the only place a guest token is minted."""
        client = self.fresh_client()
        self.seed_session_cart([(self.product, quantity)], client=client)
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=email),
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"guest-payment-{uuid4().hex[:12]}",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return client, Order.objects.get(id=res.data["id"]), res.data["guest_token"]

    @staticmethod
    def token_header(token):
        return {TOKEN_HEADER: token}

    def intent(self, client, order, token):
        return client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": order.id},
            format="json",
            **self.token_header(token),
        )

    def verify(self, client, order, token, **overrides):
        payload = {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": "pay_GUEST0001",
            "razorpay_signature": "sig",
        }
        payload.update(overrides)
        return client.post(
            "/api/v1/store/orders/payment/verify/",
            payload,
            format="json",
            **self.token_header(token),
        )

    def check_uniform_miss(self, response):
        self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(response.data["error"], "Order not found")


@tag("orders")
class GuestPaymentAuthorizationTests(GuestPaymentTestBase):
    def test_guest_can_create_intent_and_verify_payment_with_the_token(self):
        self.razorpay_mock(order_id="order_GUESTINTENT")
        client, order, token = self.make_guest_order()

        intent = self.intent(client, order, token)

        self.assertEqual(intent.status_code, 200, intent.data)
        self.assertEqual(intent.data["order_id"], order.id)
        self.assertEqual(intent.data["amount"], 104900)
        self.assertEqual(intent.data["amount_in_rupees"], Decimal("1049.00"))
        # The wire type the schema publishes.
        self.assertIsInstance(intent.json()["amount_in_rupees"], float)
        self.assertEqual(intent.data["currency"], "INR")
        self.assertNotIn(token, intent.content.decode())
        self.assertNotIn("guest_token", intent.data)
        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, intent.data["razorpay_order_id"])

        verify = self.verify(client, order, token)

        self.assertEqual(verify.status_code, 200, verify.data)
        self.assertEqual(verify.data["status"], "confirmed")
        self.assertNotIn(token, verify.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_GUEST0001")

    def test_guest_payment_with_no_token_is_the_uniform_miss(self):
        self.razorpay_mock(order_id="order_NOTOKEN")
        client, order, _token = self.make_guest_order()

        intent = client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        verify = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_NOTOKEN",
                "razorpay_payment_id": "pay_NOTOKEN",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        unknown = client.post(
            "/api/v1/store/orders/payment/", {"order_id": 999999}, format="json"
        )

        self.check_uniform_miss(intent)
        self.check_uniform_miss(verify)
        self.check_uniform_miss(unknown)
        # The same bytes for "no credential" and "no such row": the answer is
        # not an order-existence oracle.
        self.assertEqual(intent.content, unknown.content)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")

    def test_guest_payment_with_another_guests_token_is_the_uniform_miss(self):
        self.razorpay_mock(order_id="order_MINE")
        mine_client, mine, mine_token = self.make_guest_order()
        theirs_client, _theirs, theirs_token = self.make_guest_order(
            email=SECOND_GUEST_EMAIL
        )
        self.assertEqual(self.intent(mine_client, mine, mine_token).status_code, 200)
        mine.refresh_from_db()

        stolen_intent = self.intent(theirs_client, mine, theirs_token)
        stolen_verify = self.verify(theirs_client, mine, theirs_token)

        self.check_uniform_miss(stolen_intent)
        self.check_uniform_miss(stolen_verify)
        self.assertEqual(stolen_intent.content, stolen_verify.content)
        mine.refresh_from_db()
        self.assertEqual(mine.status, "pending")
        self.assertEqual(mine.payment_status, "pending")
        self.assertIsNone(mine.razorpay_payment_id)

    def test_guest_payment_miss_writes_nothing(self):
        self.razorpay_mock(order_id="order_MISS")
        client, order, token = self.make_guest_order()
        reservation = order.stock_reservations.get()
        cart = self.current_cart(client)
        before = (
            order.status,
            order.payment_status,
            order.razorpay_order_id,
            order.razorpay_payment_id,
            order.paid_at,
        )

        intent = self.intent(client, order, "not-" + token)
        verify = self.verify(
            client, order, "not-" + token, razorpay_order_id="order_MISS"
        )

        self.check_uniform_miss(intent)
        self.check_uniform_miss(verify)
        order.refresh_from_db()
        self.assertEqual(
            (
                order.status,
                order.payment_status,
                order.razorpay_order_id,
                order.razorpay_payment_id,
                order.paid_at,
            ),
            before,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, StockReservation.Status.ACTIVE)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(PaymentEvent.objects.exists())
        self.assertFalse(
            AuditEvent.objects.filter(
                order=order,
                event_type__in=[
                    AuditEvent.EventType.PAYMENT_INITIATED,
                    AuditEvent.EventType.PAYMENT_VERIFIED,
                ],
            ).exists()
        )
        self.assertEqual(
            list(cart.items.values_list("product_id", "quantity")),
            [(self.product.id, 2)],
        )

    def test_account_payment_path_is_unchanged(self):
        self.razorpay_mock(order_id="order_ACCOUNT")
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([(self.product, 2)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])

        intent = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(intent.status_code, 200, intent.data)
        order.refresh_from_db()
        verify = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_ACCOUNT",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verify.status_code, 200, verify.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_ACCOUNT")
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)

        # The guest door opened beside it: the same endpoint pays a guest order
        # with that order's token, and only because of it.
        self.razorpay_mock(order_id="order_GUESTALSO")
        guest_client, guest_order, guest_token = self.make_guest_order(quantity=1)
        guest_intent = self.intent(guest_client, guest_order, guest_token)
        self.assertEqual(guest_intent.status_code, 200, guest_intent.data)

    def test_a_guest_order_is_never_reachable_as_user_request_user(self):
        self.razorpay_mock(order_id="order_NOTYOURS")
        guest_client, guest_order, token = self.make_guest_order()
        self.make_user("buyer")
        self.api_login("buyer")

        account_intent = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": guest_order.id}, format="json"
        )
        account_verify = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": guest_order.id,
                "razorpay_order_id": "order_NOTYOURS",
                "razorpay_payment_id": "pay_NOTYOURS",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.check_uniform_miss(account_intent)
        self.check_uniform_miss(account_verify)
        guest_order.refresh_from_db()
        self.assertIsNone(guest_order.razorpay_payment_id)
        self.assertEqual(guest_order.payment_status, "pending")

        # The token is the discriminator: same row, same endpoint.
        paid = self.intent(guest_client, guest_order, token)
        self.assertEqual(paid.status_code, 200, paid.data)

        # The guest read path answers by the same rule.
        read = guest_client.get(
            f"/api/v1/store/orders/guest/{guest_order.order_number}/",
            **self.token_header(token),
        )
        self.assertEqual(read.status_code, 200, read.data)
        wrong_number = guest_client.get(
            "/api/v1/store/orders/guest/ORD-1999-999999/", **self.token_header(token)
        )
        self.check_uniform_miss(wrong_number)

    def test_signature_rejected_request_writes_no_capture_and_touches_no_other_order(
        self,
    ):
        self.razorpay_mock(order_id="order_FIRST")
        first_client, first, first_token = self.make_guest_order()
        first_intent = self.intent(first_client, first, first_token)
        self.assertEqual(first_intent.status_code, 200, first_intent.data)

        client_mock = self.razorpay_mock(order_id="order_SECOND")
        second_client, second, second_token = self.make_guest_order(
            email=SECOND_GUEST_EMAIL
        )
        second_intent = self.intent(second_client, second, second_token)
        self.assertEqual(second_intent.status_code, 200, second_intent.data)
        self.razorpay_fail_signature(client_mock)
        first.refresh_from_db()
        second.refresh_from_db()

        res = self.verify(first_client, first, first_token)

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment verification failed")
        first.refresh_from_db()
        self.assertEqual(first.status, "pending")
        self.assertEqual(first.payment_status, "failed")
        self.assertIsNone(first.razorpay_payment_id)
        self.assertIsNone(first.paid_at)
        self.assertEqual(
            first.stock_reservations.get().status, StockReservation.Status.RELEASED
        )
        second.refresh_from_db()
        self.assertEqual(second.status, "pending")
        self.assertEqual(second.payment_status, "pending")
        self.assertIsNone(second.razorpay_payment_id)
        self.assertEqual(
            second.stock_reservations.get().status, StockReservation.Status.ACTIVE
        )
        self.assertEqual(second.status_events.count(), 1)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(PaymentEvent.objects.exists())

        # The caller's token is not a licence for someone else's gateway order:
        # the failure branch must leave that order alone too.
        forged = self.verify(
            first_client,
            first,
            first_token,
            razorpay_order_id=second.razorpay_order_id,
        )
        self.assertEqual(forged.status_code, 400, forged.data)
        second.refresh_from_db()
        self.assertEqual(second.payment_status, "pending")
        self.assertEqual(
            second.stock_reservations.get().status, StockReservation.Status.ACTIVE
        )
        self.assertEqual(second.status_events.count(), 1)

    def test_full_guest_purchase_flow_captures_stock_holds_and_emails_the_guest(self):
        self.razorpay_mock(order_id="order_FLOW")
        client, order, token = self.make_guest_order()
        reservation = order.stock_reservations.get()

        intent = self.intent(client, order, token)
        self.assertEqual(intent.status_code, 200, intent.data)
        order.refresh_from_db()
        verify = self.verify(client, order, token, razorpay_payment_id="pay_FLOW")

        self.assertEqual(verify.status_code, 200, verify.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_FLOW")
        self.assertIsNotNone(order.paid_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 8)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, StockReservation.Status.CONVERTED)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.delta, -2)
        self.assertEqual(order.recipient, order.guest_email)

        outbox = NotificationOutbox.objects.get(
            event_type=AuditEvent.EventType.ORDER_PAID
        )
        self.assertEqual(outbox.payload["order"]["pk"], order.id)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [order.guest_email])


@tag("orders")
class GuestPaymentTokenBoundaryTests(GuestPaymentTestBase):
    def test_guest_verify_with_no_token_is_the_uniform_miss(self):
        self.razorpay_mock(order_id="order_VERIFY")
        client, order, token = self.make_guest_order()
        intent = self.intent(client, order, token)
        self.assertEqual(intent.status_code, 200, intent.data)
        order.refresh_from_db()

        verify = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_VERIFY",
                "razorpay_signature": "sig",
            },
            format="json",
        )

        self.check_uniform_miss(verify)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")

    def test_unknown_order_id_with_a_guest_token_is_the_uniform_miss(self):
        self.razorpay_mock(order_id="order_UNKNOWN")
        client, _order, token = self.make_guest_order()

        intent = client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": 999999},
            format="json",
            **self.token_header(token),
        )
        verify = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": 999999,
                "razorpay_order_id": "order_UNKNOWN",
                "razorpay_payment_id": "pay_UNKNOWN",
                "razorpay_signature": "sig",
            },
            format="json",
            **self.token_header(token),
        )

        self.assertEqual(intent.status_code, 404, intent.data)
        self.assertEqual(verify.status_code, 404, verify.data)
        self.check_uniform_miss(intent)
        self.check_uniform_miss(verify)

    def test_non_numeric_order_id_with_a_guest_token_is_the_uniform_miss(self):
        self.razorpay_mock(order_id="order_NAN")
        client, _order, token = self.make_guest_order()

        intent = client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": "not-an-order-id"},
            format="json",
            **self.token_header(token),
        )
        verify = client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": "not-an-order-id",
                "razorpay_order_id": "order_NAN",
                "razorpay_payment_id": "pay_NAN",
                "razorpay_signature": "sig",
            },
            format="json",
            **self.token_header(token),
        )

        self.assertEqual(intent.status_code, 404, intent.data)
        self.assertEqual(verify.status_code, 404, verify.data)
        self.check_uniform_miss(intent)
        self.check_uniform_miss(verify)

    def test_a_blank_token_is_the_uniform_miss(self):
        client, order, _token = self.make_guest_order()

        intent = client.post(
            "/api/v1/store/orders/payment/",
            {"order_id": order.id},
            format="json",
            **self.token_header("   "),
        )

        self.assertEqual(intent.status_code, 404, intent.data)
        self.check_uniform_miss(intent)

    def test_a_token_at_the_column_width_is_still_accepted(self):
        self.razorpay_mock(order_id="order_WIDTH")
        client, order, _token = self.make_guest_order()
        order.guest_token = "w" * 64
        order.save(update_fields=["guest_token"])

        accepted = self.intent(client, order, "w" * 64)
        rejected = self.intent(client, order, "w" * 65)

        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.check_uniform_miss(rejected)

    def test_an_account_order_is_not_payable_through_the_guest_token_branch(self):
        self.razorpay_mock(order_id="order_ACCOUNTONLY")
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([(self.product, 1)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        account_order = Order.objects.get(id=res.data["id"])
        probe = self.fresh_client()

        intent = probe.post(
            "/api/v1/store/orders/payment/",
            {"order_id": account_order.id},
            format="json",
            **self.token_header("g" * 43),
        )

        self.check_uniform_miss(intent)

    def test_the_guest_token_is_absent_from_payment_output_audit_and_logs(self):
        self.razorpay_mock(order_id="order_SECRET")
        client, order, token = self.make_guest_order()

        with self.assertLogs("common.audit", level="INFO") as captured:
            intent = self.intent(client, order, token)
            self.assertEqual(intent.status_code, 200, intent.data)
            order.refresh_from_db()
            verify = self.verify(client, order, token)
            self.assertEqual(verify.status_code, 200, verify.data)

        for response in (intent, verify):
            self.assertNotIn(token, response.content.decode())
            self.assertNotIn("guest_token", response.data)
        audit_detail = json.dumps(
            list(AuditEvent.objects.values_list("detail", flat=True))
        )
        self.assertNotIn(token, audit_detail)
        self.assertNotIn(token, "\n".join(captured.output))
        self.assertNotIn(token, json.dumps(OrderSerializer(order).data))


@tag("orders")
class GuestPaymentThrottleTests(GuestPaymentTestBase):
    def test_guest_payment_has_an_ip_and_token_scope(self):
        self.assertIn("guest_payment", api_settings.DEFAULT_THROTTLE_RATES)
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["guest_payment"] = "1/min"
        rates["payment"] = "100/min"
        self.razorpay_mock(order_id="order_THROTTLE").order.create.side_effect = [
            {"id": "order_THROTTLE_ONE"},
            {"id": "order_THROTTLE_TWO"},
        ]
        client, order, token = self.make_guest_order()
        other_client, other_order, other_token = self.make_guest_order(
            email=SECOND_GUEST_EMAIL
        )

        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.intent(client, order, token)
            blocked = self.intent(client, order, token)
            other = self.intent(other_client, other_order, other_token)
            cache.clear()

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(blocked.status_code, 429, blocked.data)
        # A different token is a different budget even from the same IP.
        self.assertEqual(other.status_code, 200, other.data)

    def test_guest_verify_is_throttled_by_the_same_scope(self):
        self.assertIn("guest_payment", api_settings.DEFAULT_THROTTLE_RATES)
        self.razorpay_mock(order_id="order_VERIFYTHROTTLE")
        client, order, token = self.make_guest_order()
        intent = self.intent(client, order, token)
        self.assertEqual(intent.status_code, 200, intent.data)
        order.refresh_from_db()

        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["guest_payment"] = "1/min"
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.verify(client, order, token)
            blocked = self.verify(client, order, token)
            cache.clear()

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(blocked.status_code, 429, blocked.data)

    def test_account_requests_do_not_spend_the_guest_budget(self):
        self.assertIn("guest_payment", api_settings.DEFAULT_THROTTLE_RATES)
        self.razorpay_mock(order_id="order_ACCTTHROTTLE")
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([(self.product, 2)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])

        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["guest_payment"] = "1/min"
        rates["payment"] = "100/min"
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )
            order.refresh_from_db()
            second = self.client.post(
                "/api/v1/store/orders/payment/",
                {"order_id": order.id},
                format="json",
            )
            cache.clear()

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.status_code, 200, second.data)
