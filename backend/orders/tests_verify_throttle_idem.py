"""#111 residuals C1+C2: authenticated verify throttle + intent idempotency.

C1: ``verify_payment`` carried only the two guest throttles, both of which
return ``None`` for a logged-in caller, so an authenticated verify -- which
now pays a provider fetch per attempt -- had no budget at all. The account
budget reuses the existing ``payment`` rate config, keyed by user pk.

C2: two concurrent first-time ``create_payment`` calls could both pass the
unlocked pre-check and both mint a gateway order; the loser adopted the
winner's stored id but its mint was already an orphan. The mint now runs
under the order row lock with a deterministic per-(order, amount) receipt,
so the loser reuses the winner's intent and mints nothing. The threaded
pin is PostgreSQL-only proof (row locks are a no-op on SQLite), like
``orders.tests_gate0_refund_race``.
"""

import threading
import time
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TransactionTestCase, override_settings, tag
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from common.models import AuditEvent
from orders.models import Order
from orders.tests import OrderTestBase
from orders.views.payment import verify_payment


def _rates(**overrides):
    rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
    rates.update(overrides)
    return rates


@tag("orders")
class AuthenticatedVerifyThrottleTests(OrderTestBase):
    def _verify_payload(self, order, payment_id="pay_THROTTLED"):
        return {
            "order_id": order.id,
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": payment_id,
            "razorpay_signature": "sig",
        }

    def _buyer_order_with_bad_signature(self):
        client_mock = self.razorpay_mock(order_id="order_AUTHTHROTTLE")
        order = self.create_order()
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertTrue(order.razorpay_order_id)
        self.razorpay_fail_signature(client_mock)
        return order

    def test_payment_scope_is_configured_and_wired_on_verify(self):
        from orders.views.payment import _AuthenticatedVerifyThrottle

        self.assertIn("payment", api_settings.DEFAULT_THROTTLE_RATES)
        self.assertEqual(_AuthenticatedVerifyThrottle.scope, "payment")
        self.assertIn(
            _AuthenticatedVerifyThrottle, verify_payment.view_class.throttle_classes
        )

    def test_authenticated_verify_throttles_per_account(self):
        order = self._buyer_order_with_bad_signature()
        rates = _rates(payment="1/min", guest_payment="100/min", guest_verify="100/min")
        self.make_user("otherbuyer")
        other_client = self.fresh_client()
        self.api_login("otherbuyer", client=other_client)

        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            # A signature-invalid attempt still spends the budget, exactly
            # as the guest scopes count it: 400 first, then the account's
            # single-token budget is gone.
            first = self.client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order),
                format="json",
            )
            blocked = self.client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order, payment_id="pay_SECOND"),
                format="json",
            )
            # Another account on the same IP has its own budget...
            other_first = other_client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order, payment_id="pay_OTHER"),
                format="json",
            )
            # ...which is itself spent by one attempt.
            other_blocked = other_client.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order, payment_id="pay_OTHER2"),
                format="json",
            )
            cache.clear()

        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertIn("throttl", str(blocked.data).lower())
        self.assertEqual(other_first.status_code, 400, other_first.data)
        self.assertEqual(other_blocked.status_code, 429, other_blocked.data)

    def test_anonymous_verify_does_not_spend_the_account_budget(self):
        client_mock = self.razorpay_mock(order_id="order_ANONTHROTTLE")
        order = self.create_order()
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.razorpay_fail_signature(client_mock)

        rates = _rates(payment="1/min", guest_payment="100/min", guest_verify="100/min")
        anon = self.fresh_client()
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = anon.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order),
                format="json",
            )
            second = anon.post(
                "/api/v1/store/orders/payment/verify/",
                self._verify_payload(order, payment_id="pay_ANON2"),
                format="json",
            )
            cache.clear()

        # Both reach signature verification (400): the account scope must
        # not key anonymous callers, or the second would be a 429.
        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(second.status_code, 400, second.data)


@tag("orders")
class AuthenticatedVerifyThrottleKeyTests(OrderTestBase):
    def test_cache_key_is_the_account_pk_and_none_for_anonymous(self):
        from django.contrib.auth.models import AnonymousUser

        from orders.views.payment import _AuthenticatedVerifyThrottle

        rates = _rates(payment="1/min")
        factory = RequestFactory()
        other = self.make_user("keyother")

        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            throttle = _AuthenticatedVerifyThrottle()
            buyer_request = factory.post("/api/v1/store/orders/payment/verify/")
            buyer_request.user = self.buyer
            other_request = factory.post("/api/v1/store/orders/payment/verify/")
            other_request.user = other
            anon_request = factory.post("/api/v1/store/orders/payment/verify/")
            anon_request.user = AnonymousUser()

            self.assertEqual(
                throttle.get_cache_key(buyer_request, None),
                f"throttle_payment_user:{self.buyer.pk}",
            )
            self.assertEqual(
                throttle.get_cache_key(other_request, None),
                f"throttle_payment_user:{other.pk}",
            )
            self.assertIsNone(throttle.get_cache_key(anon_request, None))


@tag("orders")
class IntentFailurePinTests(OrderTestBase):
    def test_gateway_failure_inside_the_lock_logs_exactly_and_stores_nothing(self):
        client_mock = self.razorpay_mock(order_id="order_WONTSTORE")
        order = self.create_order()
        client_mock.order.create.side_effect = RuntimeError("gateway down")
        self.client.raise_request_exception = False

        with self.assertLogs("orders.views.payment", level="ERROR") as logs:
            res = self.client.post(
                "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
            )

        self.assertEqual(res.status_code, 500)
        # Exact message (not a substring): a wrapped/altered log string is a
        # changed operator contract and must fail here.
        self.assertEqual(
            logs.records[0].getMessage(),
            f"Payment intent creation failed for order {order.id}",
        )
        self.assertIsNotNone(logs.records[0].exc_info)
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 100000,
                "currency": "INR",
                "receipt": f"order_{order.id}_100000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )
        order.refresh_from_db()
        self.assertIsNone(order.razorpay_order_id)
        self.assertIsNone(order.razorpay_order_minor_units)
        self.assertFalse(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).exists()
        )


class BlockingIntentAdapter:
    """Fake provider adapter: records mints, blocks the first until released.

    Every mint is recorded as a gateway ``created`` (unpaid) order, so a
    losing mint -- if one ever escapes -- is provably unpaid-only.
    """

    calls = []
    minted = []
    entered = None
    release = None
    _lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.minted = []
        cls.entered = threading.Event()
        cls.release = threading.Event()
        cls._lock = threading.Lock()

    def create_order_intent(self, amount_minor, currency, receipt):
        with type(self)._lock:
            type(self).calls.append((amount_minor, currency, receipt))
            gateway_id = f"order_RACE_{len(type(self).calls)}"
            type(self).minted.append((gateway_id, "created"))
            first = len(type(self).calls) == 1
        if first:
            type(self).entered.set()
            type(self).release.wait(timeout=10)
        return gateway_id

    def verify_payment_signature(self, payload):
        raise AssertionError("create_payment must not verify signatures")

    def fetch_payment_record(self, payment_id):
        raise AssertionError("create_payment must not fetch payments")

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        raise AssertionError("create_payment must not create refunds")

    def verify_webhook_signature(self, raw_body, signature):
        raise AssertionError("create_payment must not verify webhooks")


@tag("orders")
class ConcurrentIntentCreationTests(TransactionTestCase):
    """Two threaded first-time creates mint once and store one id (PG)."""

    reset_sequences = True

    def test_concurrent_first_time_create_mints_one_gateway_order(self):
        from django.contrib.auth import get_user_model

        buyer = get_user_model().objects.create_user(
            username="racebuyer", password="S3cure-Passphrase!"
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Race Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="pending",
            total_amount=Decimal("10.00"),
            currency="INR",
        )
        BlockingIntentAdapter.reset()
        cache.clear()

        results = []
        errors = []
        results_lock = threading.Lock()

        def attempt():
            client = APIClient()
            client.force_authenticate(user=buyer)
            try:
                res = client.post(
                    "/api/v1/store/orders/payment/",
                    {"order_id": order.id},
                    format="json",
                )
                with results_lock:
                    results.append((res.status_code, res.data))
            except Exception as exc:  # noqa: BLE001 -- asserted below with repr
                with results_lock:
                    errors.append(repr(exc))
            finally:
                connection.close()

        adapter_path = f"{__name__}.BlockingIntentAdapter"
        with override_settings(PAYMENT_PROVIDER_ADAPTER=adapter_path):
            first = threading.Thread(target=attempt)
            second = threading.Thread(target=attempt)
            first.start()
            self.assertTrue(
                BlockingIntentAdapter.entered.wait(timeout=5),
                "first mint never reached the gateway",
            )
            second.start()
            # Let the second thread reach its gate while the first mint is
            # held open, then let the first mint and store land.
            time.sleep(0.3)
            BlockingIntentAdapter.release.set()
            first.join(timeout=15)
            second.join(timeout=15)

        self.assertFalse(first.is_alive(), "first create thread hung")
        self.assertFalse(second.is_alive(), "second create thread hung")
        self.assertEqual(errors, [])
        self.assertEqual([status for status, _ in results], [200, 200], results)
        shared_id = results[0][1]["razorpay_order_id"]
        self.assertEqual(results[1][1]["razorpay_order_id"], shared_id)

        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, shared_id)
        self.assertEqual(order.razorpay_order_minor_units, 1000)
        # Exactly one gateway mint, with the deterministic receipt.
        self.assertEqual(
            BlockingIntentAdapter.calls,
            [(1000, "INR", f"order_{order.id}_1000")],
        )
        minted_ids = {gateway_id for gateway_id, _ in BlockingIntentAdapter.minted}
        self.assertIn(shared_id, minted_ids)
        # Any loser mint (none expected now) is unpaid-only: still a bare
        # gateway "created" order, never captured.
        for gateway_id, status in BlockingIntentAdapter.minted:
            if gateway_id != shared_id:
                self.assertEqual(status, "created")
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type=AuditEvent.EventType.PAYMENT_INITIATED,
            ).count(),
            1,
        )
