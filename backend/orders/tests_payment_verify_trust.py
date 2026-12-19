"""#111: verify commits a sale only on provider-confirmed amount/currency/status.

The signature is the first gate; after it passes, the provider's own payment
record must bind to the order (exact minor units, order currency,
``captured``) before any stock, coupon or status write. Two-phase (#178
precedent): the fetch runs OUTSIDE any lock against an unlocked snapshot,
then a short locked transaction re-runs the processed/reference gates and
revalidates the fetched record purely against the locked row — no network
under the row lock, and no stale-total sale if a money column changed
during the fetch. A replay of an already-processed order never
refetches. Every refusal is audited and leaves the order pending with no
sale movement.
"""

import hashlib
import hmac
import threading
import time
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common.models import AuditEvent
from orders.models import Order, OrderItem
from orders.provider import (
    PaymentRecord,
    ProviderMismatch,
    ProviderPaymentNotFound,
    ProviderSignatureRejected,
    ProviderUnavailable,
    payment_record_from_raw,
    validate_payment,
)
from orders.tests import OrderTestBase
from products.models import Product, StockMovement, StockReservation

TRUST_SECRET = "trust-fake-adapter-secret"


def _sign(gateway_order_id, payment_id):
    """The signature triple binding the gateway order id to the payment id."""
    message = f"{gateway_order_id}|{payment_id}".encode()
    return hmac.new(TRUST_SECRET.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _fetched(order, **overrides):
    """A realistic Razorpay payment entity for a 1000.00 INR order."""
    fetched = {
        "id": "pay_TRUST1",
        "entity": "payment",
        "amount": 100000,
        "currency": "INR",
        "status": "captured",
        "order_id": order.razorpay_order_id,
        "international": False,
        "method": "card",
        "amount_refunded": 0,
        "refund_status": None,
        "captured": True,
        "description": "Payment for order",
        "bank": "HDFC",
        "wallet": None,
        "vpa": None,
        "email": "buyer@example.com",
        "contact": "+919876543210",
        "notes": [],
        "fee": 2500,
        "tax": 450,
        "error_code": None,
        "error_description": None,
        "created_at": 1734300000,
    }
    fetched.update(overrides)
    return fetched


class TrustFakeAdapter:
    """Provider seam double: real HMAC signature, canned fetched payment."""

    fetched = None
    fetch_error = None
    calls = []
    mints = []
    hold_fetch = False
    fetch_entered = None
    fetch_release = None

    @classmethod
    def reset(cls):
        cls.fetched = None
        cls.fetch_error = None
        cls.calls = []
        cls.mints = []
        cls.hold_fetch = False
        cls.fetch_entered = threading.Event()
        cls.fetch_release = threading.Event()

    def verify_payment_signature(self, payload):
        type(self).calls.append(("verify_payment_signature", payload))
        expected = _sign(
            payload.get("razorpay_order_id"), payload.get("razorpay_payment_id")
        )
        if payload.get("razorpay_signature") != expected:
            raise ProviderSignatureRejected("bad signature")

    def fetch_payment_record(self, payment_id):
        type(self).calls.append(("fetch_payment_record", payment_id))
        if type(self).hold_fetch:
            type(self).fetch_entered.set()
            type(self).fetch_release.wait(timeout=10)
        if type(self).fetch_error is not None:
            raise type(self).fetch_error
        return payment_record_from_raw(type(self).fetched)

    def create_order_intent(self, amount_minor, currency, receipt):
        type(self).mints.append((amount_minor, currency, receipt))
        return "order_TRUST1"

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        raise AssertionError("verify must not create refunds")

    def fetch_refund(self, payment_id, refund_id):
        raise AssertionError("verify must not fetch refunds")

    def verify_webhook_signature(self, raw_body, signature):
        raise AssertionError("verify tests do not deliver webhooks")


@tag("orders")
class ValidatePaymentTrustTests(SimpleTestCase):
    """Core binding: malformed provider fields refuse, never crash or pass."""

    def _record(self, **overrides):
        fields = {
            "id": "pay_TRUST1",
            "gateway_order_id": "order_TRUST1",
            "amount_minor": 100000,
            "currency": "INR",
            "status": "captured",
            "raw": {},
        }
        fields.update(overrides)
        return PaymentRecord(**fields)

    def _validate(self, record, **expectations):
        merged = {
            "claimed_payment_id": "pay_TRUST1",
            "expected_order_id": "order_TRUST1",
            "expected_minor_units": 100000,
            "expected_currency": "INR",
        }
        merged.update(expectations)
        return validate_payment(record, **merged)

    def test_a_bound_captured_record_passes(self):
        self.assertIsInstance(self._validate(self._record()), PaymentRecord)

    def test_blank_currency_on_both_sides_never_binds(self):
        with self.assertRaises(ProviderMismatch) as caught:
            self._validate(self._record(currency=""), expected_currency="")
        self.assertEqual(caught.exception.reason, "currency_mismatch")

    def test_non_string_status_is_refused_not_a_crash(self):
        with self.assertRaises(ProviderMismatch) as caught:
            self._validate(self._record(status=["captured"]))
        self.assertEqual(caught.exception.reason, "status_not_captured")
        self.assertFalse(caught.exception.terminal)


@tag("orders")
class PaymentVerifyTrustTests(OrderTestBase):
    """End-to-end verify through the fake adapter seam (no SDK patch)."""

    def setUp(self):
        super().setUp()
        from django.test import override_settings

        TrustFakeAdapter.reset()
        ctx = override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.TrustFakeAdapter")
        ctx.enable()
        self.addCleanup(ctx.disable)

    def _prepare(self, payment_id="pay_TRUST1"):
        order = self.create_order()
        self.assertEqual(order.total_amount, Decimal("1000.00"))
        self.assertEqual(order.currency, "INR")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            TrustFakeAdapter.mints, [(100000, "INR", f"order_{order.id}_100000")]
        )
        order.refresh_from_db()
        self.assertEqual(order.razorpay_order_id, "order_TRUST1")
        payload = {
            "order_id": order.id,
            "razorpay_order_id": "order_TRUST1",
            "razorpay_payment_id": payment_id,
            "razorpay_signature": _sign("order_TRUST1", payment_id),
        }
        return order, payload

    def _verify(self, payload):
        return self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

    def _assert_no_sale(self, order, payment_status="pending"):
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, payment_status)
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        self.assertEqual(self.product.variants.get().stock, 10)
        self.assertFalse(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=self.product
            ).exists()
        )

    def _audit_reason(self, order):
        audit = (
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
            )
            .order_by("-created_at")
            .first()
        )
        self.assertIsNotNone(audit)
        return audit.detail.get("reason")

    def test_captured_bound_payment_commits_exactly_one_sale(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order)
        res = self._verify(payload)
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TRUST1")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(self.product.variants.get().stock, 8)
        movements = StockMovement.objects.filter(
            reason=StockMovement.Reason.SALE, product=self.product
        )
        self.assertEqual(movements.count(), 1)
        self.assertEqual(movements.get().delta, -2)
        self.assertEqual(
            [call[0] for call in TrustFakeAdapter.calls],
            ["verify_payment_signature", "fetch_payment_record"],
        )

    def test_bad_signature_never_fetches_and_writes_no_sale(self):
        order, payload = self._prepare()
        payload["razorpay_signature"] = "0" * 64
        TrustFakeAdapter.fetched = _fetched(order)
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            [
                call
                for call in TrustFakeAdapter.calls
                if call[0] == "fetch_payment_record"
            ],
            [],
        )
        self._assert_no_sale(order, payment_status="failed")

    def test_amount_mismatch_refuses_without_sale_and_releases_holds(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order, amount=99000)
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not match this order")
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "amount_mismatch")
        self.assertEqual(order.stock_reservations.get().status, "released")

    def test_currency_mismatch_refuses_without_sale(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order, currency="USD")
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not match this order")
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "currency_mismatch")

    def test_not_captured_refuses_without_sale_and_preserves_holds(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order, status="authorized", captured=False)
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not match this order")
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "status_not_captured")
        self.assertEqual(order.stock_reservations.get().status, "active")

    def test_malformed_provider_status_refuses_without_sale(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order, status=["captured"])
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "status_not_captured")

    def test_provider_unavailable_is_retryable_and_writes_no_sale(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetch_error = ProviderUnavailable("ServerError: boom")
        res = self._verify(payload)
        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(
            res.data["error"], "Payment confirmation is unavailable; please retry"
        )
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "provider_unavailable")
        self.assertEqual(order.stock_reservations.get().status, "active")

    def test_unknown_provider_payment_is_a_mismatch_not_a_retry(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetch_error = ProviderPaymentNotFound("pay_TRUST1")
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)
        self.assertEqual(self._audit_reason(order), "provider_payment_not_found")

    def test_replay_after_success_never_refetches_or_resells(self):
        order, payload = self._prepare()
        TrustFakeAdapter.fetched = _fetched(order)
        first = self._verify(payload)
        self.assertEqual(first.status_code, 200, first.data)
        # The provider is unreachable for the replay: the already-processed
        # order must answer from its locked row, not from a new fetch.
        TrustFakeAdapter.fetch_error = ProviderUnavailable("ServerError: boom")
        TrustFakeAdapter.calls = []
        second = self._verify(payload)
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(second.data["error"], "This order has already been processed")
        self.assertEqual(
            [
                call
                for call in TrustFakeAdapter.calls
                if call[0] == "fetch_payment_record"
            ],
            [],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(self.product.variants.get().stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=self.product
            ).count(),
            1,
        )


@tag("orders")
class ConcurrentPaymentVerifyTrustTests(TransactionTestCase):
    """Two-thread verify races on PostgreSQL row locks (skipped elsewhere)."""

    reset_sequences = True

    def _setup_order(self):
        buyer = User.objects.create_user(
            username="trustracebuyer", password="S3cure-Passphrase!"
        )
        product = Product.objects.create(
            name="Trust Race Attar",
            description="",
            price=Decimal("500.00"),
            size=50,
            stock=10,
            category="Floral",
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
            total_amount=Decimal("1000.00"),
            currency="INR",
            razorpay_order_id="order_TRUSTC1",
            razorpay_order_minor_units=100000,
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        StockReservation.objects.create(
            product=product,
            order=order,
            owner=buyer,
            quantity=2,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timezone.timedelta(hours=1),
        )
        TrustFakeAdapter.reset()
        TrustFakeAdapter.fetched = {
            "id": "pay_TRUSTC1",
            "entity": "payment",
            "amount": 100000,
            "currency": "INR",
            "status": "captured",
            "order_id": "order_TRUSTC1",
            "international": False,
            "method": "card",
            "amount_refunded": 0,
            "refund_status": None,
            "captured": True,
            "created_at": 1734300000,
        }
        payload = {
            "order_id": order.id,
            "razorpay_order_id": "order_TRUSTC1",
            "razorpay_payment_id": "pay_TRUSTC1",
            "razorpay_signature": _sign("order_TRUSTC1", "pay_TRUSTC1"),
        }
        return buyer, product, order, payload

    def _run_verify(self, buyer, payload, results, errors, key):
        client = APIClient()
        client.force_authenticate(user=buyer)
        try:
            res = client.post(
                "/api/v1/store/orders/payment/verify/", payload, format="json"
            )
            results[key] = res.status_code
        except Exception as exc:  # noqa: BLE001 -- asserted below with repr
            errors[key] = repr(exc)
        finally:
            connection.close()

    def test_concurrent_double_verify_commits_exactly_one_sale(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock race is only real on PostgreSQL")
        from django.core.cache import cache
        from django.test import override_settings

        buyer, product, order, payload = self._setup_order()
        TrustFakeAdapter.hold_fetch = True
        cache.clear()
        results, errors = {}, {}
        first = threading.Thread(
            target=self._run_verify, args=(buyer, payload, results, errors, "first")
        )
        second = threading.Thread(
            target=self._run_verify, args=(buyer, payload, results, errors, "second")
        )
        with override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.TrustFakeAdapter"):
            first.start()
            self.assertTrue(
                TrustFakeAdapter.fetch_entered.wait(timeout=5),
                "first verify never reached the provider fetch",
            )
            second.start()
            time.sleep(0.3)
            TrustFakeAdapter.fetch_release.set()
            first.join(timeout=15)
            second.join(timeout=15)
        self.assertFalse(first.is_alive(), "first verify thread hung")
        self.assertFalse(second.is_alive(), "second verify thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(sorted(results.values()), [200, 400])
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("confirmed", "captured")
        )
        self.assertEqual(order.razorpay_payment_id, "pay_TRUSTC1")
        product.refresh_from_db()
        self.assertEqual(product.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=product
            ).count(),
            1,
        )
        # Fetch-once is NOT the invariant: both verifies may fetch in
        # phase A (outside any lock); the locked already-processed gate is
        # what commits exactly one sale above.

    def test_repricing_during_fetch_never_sells_at_the_stale_total(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock race is only real on PostgreSQL")
        from django.core.cache import cache
        from django.test import override_settings

        buyer, product, order, payload = self._setup_order()
        TrustFakeAdapter.hold_fetch = True
        cache.clear()
        results, errors = {}, {}
        repriced = threading.Event()

        def reprice():
            try:
                Order.objects.filter(pk=order.pk).update(
                    total_amount=Decimal("2000.00")
                )
                repriced.set()
            except Exception as exc:  # noqa: BLE001 -- asserted below with repr
                errors["reprice"] = repr(exc)
            finally:
                connection.close()

        verifier = threading.Thread(
            target=self._run_verify, args=(buyer, payload, results, errors, "verify")
        )
        repricer = threading.Thread(target=reprice)
        with override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.TrustFakeAdapter"):
            verifier.start()
            self.assertTrue(
                TrustFakeAdapter.fetch_entered.wait(timeout=5),
                "verify never reached the provider fetch",
            )
            repricer.start()
            # Give the repricing its chance to land while the provider
            # fetch is in flight (no lock is held then, so it can). The
            # assertion below is the invariant, not this timing: whatever
            # lands before the locked phase, no sale may commit at the
            # stale snapshot total.
            repriced.wait(timeout=2.0)
            TrustFakeAdapter.fetch_release.set()
            verifier.join(timeout=15)
            repricer.join(timeout=15)
        self.assertFalse(verifier.is_alive(), "verify thread hung")
        self.assertFalse(repricer.is_alive(), "reprice thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(results, {"verify": 400})
        order.refresh_from_db()
        self.assertEqual(order.total_amount, Decimal("2000.00"))
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertFalse(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=product
            ).exists()
        )
        audit = (
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
            )
            .order_by("-id")
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertEqual(audit.detail.get("reason"), "amount_mismatch")
        self.assertEqual(order.stock_reservations.get().status, "released")
