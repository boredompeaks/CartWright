"""#111 provider confirmation, #66 vocab derivation, #115 deadlock retry."""

from decimal import Decimal
from unittest import mock

import razorpay
from django.db import OperationalError
from django.test import SimpleTestCase, tag

from common.models import AuditEvent
from common.money import to_minor_units
from orders import provider, webhooks
from orders.inventory import _is_deadlock, with_deadlock_retries
from orders.state import CAPTURED_SALE_PAYMENT_STATUSES
from orders.tests import OrderTestBase
from orders.views import payment as payment_views
from products.models import StockMovement


def _fetched(order, payment_id="pay_TEST001", **overrides):
    fetched = {
        "id": payment_id,
        "order_id": order.razorpay_order_id,
        "amount": to_minor_units(order.total_amount, order.currency),
        "currency": order.currency,
        "status": "captured",
    }
    fetched.update(overrides)
    return fetched


@tag("orders")
class ProviderVocabPinTests(SimpleTestCase):
    def test_captured_states_derivation_is_pinned(self):
        # Hand-written oracles, deliberately different sets: the webhook's
        # captured family is the machine's was-captured closure; the provider
        # confirm accepts only the provider status whose full fetched amount
        # is currently held (#159 F1).
        self.assertEqual(
            set(webhooks.CAPTURED_PAYMENT_STATES),
            {"captured", "partially_refunded", "refunded"},
        )
        self.assertIs(webhooks.CAPTURED_PAYMENT_STATES, CAPTURED_SALE_PAYMENT_STATUSES)
        self.assertEqual(set(provider.ACCEPTED_PAYMENT_STATUSES), {"captured"})


@tag("orders")
class DeadlockRetryHelperTests(SimpleTestCase):
    def test_deadlock_once_then_success_runs_fn_twice(self):
        calls = []

        def fn(order):
            calls.append(order)
            if len(calls) == 1:
                raise OperationalError("deadlock detected")
            return "sold"

        self.assertEqual(with_deadlock_retries(fn, "o1", attempts=3), "sold")
        self.assertEqual(calls, ["o1", "o1"])

    def test_non_deadlock_operational_error_is_not_retried(self):
        calls = []

        def fn():
            calls.append(1)
            raise OperationalError("connection refused")

        with self.assertRaises(OperationalError):
            with_deadlock_retries(fn, attempts=3)
        self.assertEqual(len(calls), 1)

    def test_deadlock_exhaustion_reraises_after_bounded_attempts(self):
        calls = []

        def fn():
            calls.append(1)
            raise OperationalError("deadlock detected (40P01)")

        with self.assertRaises(OperationalError):
            with_deadlock_retries(fn, attempts=3)
        self.assertEqual(len(calls), 3)

    def test_is_deadlock_recognises_pgcode_and_rejects_locked_sqlite(self):
        self.assertTrue(_is_deadlock(OperationalError("40P01")))
        self.assertFalse(_is_deadlock(OperationalError("database is locked")))

    def test_is_deadlock_recognises_40001_text(self):
        self.assertTrue(_is_deadlock(OperationalError("40001")))

    def test_is_deadlock_recognises_pgcode_attribute_without_text(self):
        for code in ("40P01", "40001"):
            with self.subTest(pgcode=code):
                exc = OperationalError("boom")
                exc.pgcode = code
                self.assertTrue(_is_deadlock(exc))
        exc = OperationalError("boom")
        exc.pgcode = "23505"
        self.assertFalse(_is_deadlock(exc))

    def test_is_deadlock_recognises_cause_pgcode(self):
        cause = OperationalError("boom")
        cause.pgcode = "40001"
        exc = OperationalError("wrapped")
        exc.__cause__ = cause
        self.assertTrue(_is_deadlock(exc))

    def test_default_attempts_is_three(self):
        calls = []

        def fn():
            calls.append(1)
            raise OperationalError("deadlock detected")

        with self.assertRaises(OperationalError):
            with_deadlock_retries(fn)
        self.assertEqual(len(calls), 3)


@tag("orders")
class ProviderVerifyMismatchTests(OrderTestBase):
    def _prepare(self, payment_id="pay_TEST001", coupon=None):
        # A fresh buyer+cart per case: checkout dedups a repeat order, which
        # would leak one subTest's order into the next.
        from django.contrib.auth.models import User

        name = f"casebuyer{User.objects.count()}"
        self.make_user(name)
        self.api_login(name)
        # A fresh product per case too: earlier cases' holds consume ATS.
        self._case_product = self.make_product(
            name=f"Case {name}", price="500.00", stock=10, category="Floral"
        )
        self.seed_session_cart([(self._case_product, 2)])
        client_mock = self.razorpay_mock(order_id=f"order_CASE{User.objects.count()}")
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

    def _stub_fetch(self, client_mock, fetched):
        client_mock.payment.fetch.side_effect = None
        client_mock.payment.fetch.return_value = fetched

    def _assert_no_sale(self, order, payment_status="pending"):
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, payment_status)
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        product = getattr(self, "_case_product", self.product)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertFalse(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=product
            ).exists()
        )

    def _verify(self, payload):
        return self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

    def test_mismatch_matrix_refuses_without_writes(self):
        cases = [
            ("wrong_amount", {"amount": 1}, "amount_mismatch"),
            ("wrong_currency", {"currency": "USD"}, "currency_mismatch"),
            ("wrong_order_id", {"order_id": "order_OTHER"}, "order_id_mismatch"),
            ("wrong_payment_id", {"id": "pay_OTHER"}, "payment_id_mismatch"),
            ("status_authorized", {"status": "authorized"}, "status_not_captured"),
            ("status_failed", {"status": "failed"}, "status_not_captured"),
            ("status_created", {"status": "created"}, "status_not_captured"),
            ("amount_float", {"amount": 100000.0}, "amount_mismatch"),
            ("amount_str", {"amount": "100000"}, "amount_mismatch"),
            ("amount_bool", {"amount": True}, "amount_mismatch"),
        ]
        if self.product.price != Decimal("500.00"):
            self.skipTest("matrix assumes the fixture price")
        for name, overrides, reason in cases:
            with self.subTest(case=name):
                client_mock, order, payload = self._prepare()
                self._stub_fetch(client_mock, _fetched(order, **overrides))
                res = self._verify(payload)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], "Payment does not match this order")
                self._assert_no_sale(order)
                audit = (
                    AuditEvent.objects.filter(
                        event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                        order=order,
                    )
                    .order_by("-created_at")
                    .first()
                )
                self.assertIsNotNone(audit)
                self.assertEqual(audit.detail.get("reason"), reason)

    def test_ic6_definitive_mismatch_releases_holds(self):
        # #86 N4: a definitive (400-class) provider mismatch releases the
        # order's ACTIVE holds; the order itself stays pending and unbound.
        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order, amount=1))
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, "released")

    def test_ic6_payment_not_found_releases_holds(self):
        client_mock, order, payload = self._prepare()
        client_mock.payment.fetch.side_effect = razorpay.errors.BadRequestError(
            "no such payment"
        )
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, "released")

    def test_ic6_status_not_captured_preserves_holds(self):
        # A fetched payment that binds on identity/amount/currency but is
        # not yet captured may still capture via the webhook, so its holds
        # survive this refusal (Devin review on #162; #86 N4 transient arm).
        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order, status="authorized"))
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, "active")

    def test_ic6_terminal_provider_status_releases_holds(self):
        # PR162-delta1 P3: failed/refunded/partially_refunded can never
        # present as captured again, so their holds die now, not at TTL.
        for name, provider_status in [
            ("failed", "failed"),
            ("refunded", "refunded"),
            ("partially_refunded", "partially_refunded"),
        ]:
            with self.subTest(case=name):
                client_mock, order, payload = self._prepare()
                self._stub_fetch(client_mock, _fetched(order, status=provider_status))
                res = self._verify(payload)
                self.assertEqual(res.status_code, 400, res.data)
                self._assert_no_sale(order)
                hold = order.stock_reservations.get()
                self.assertEqual(hold.status, "released")

    def test_ic6_retryable_provider_status_still_preserves_holds(self):
        # PR162-delta1 P3: created/authorized may still capture via the
        # webhook, so their holds survive this refusal.
        for name, provider_status in [
            ("created", "created"),
            ("authorized", "authorized"),
        ]:
            with self.subTest(case=name):
                client_mock, order, payload = self._prepare()
                self._stub_fetch(client_mock, _fetched(order, status=provider_status))
                res = self._verify(payload)
                self.assertEqual(res.status_code, 400, res.data)
                self._assert_no_sale(order)
                hold = order.stock_reservations.get()
                self.assertEqual(hold.status, "active")

    def test_ic6_provider_unavailable_preserves_holds(self):
        # #86 N4: the transient 503 preserves ACTIVE holds for a retry.
        client_mock, order, payload = self._prepare()
        client_mock.payment.fetch.side_effect = razorpay.errors.ServerError("boom")
        res = self._verify(payload)
        self.assertEqual(res.status_code, 503, res.data)
        self._assert_no_sale(order)
        hold = order.stock_reservations.get()
        self.assertEqual(hold.status, "active")

    def test_provider_exception_and_timeout_answer_retryable_503(self):
        for name, side_effect in [
            ("sdk_error", razorpay.errors.ServerError("boom")),
            ("timeout", TimeoutError("timed out")),
        ]:
            with self.subTest(case=name):
                client_mock, order, payload = self._prepare()
                client_mock.payment.fetch.side_effect = side_effect
                res = self._verify(payload)
                self.assertEqual(res.status_code, 503, res.data)
                self._assert_no_sale(order)

    def test_unknown_payment_id_is_a_mismatch_not_a_retry(self):
        client_mock, order, payload = self._prepare()
        client_mock.payment.fetch.side_effect = razorpay.errors.BadRequestError(
            "no such payment"
        )
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self._assert_no_sale(order)

    def test_signature_failure_never_fetches(self):
        client_mock, order, payload = self._prepare()
        self.razorpay_fail_signature(client_mock)
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        client_mock.payment.fetch.assert_not_called()
        # The pre-existing signature-failure path marks the attempt failed.
        self._assert_no_sale(order, payment_status="failed")

    def test_captured_success_commits_once_and_binds_payment_id(self):
        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order))
        res = self._verify(payload)
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST001")
        self._case_product.refresh_from_db()
        self.assertEqual(self._case_product.variants.get().stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=self._case_product
            ).count(),
            1,
        )

    def test_refunded_provider_status_refuses_without_sale(self):
        # #159 F1: a fully refunded payment holds no money; even with a valid
        # signature and every other field bound, verify must write no sale.
        coupon = self.make_coupon(code="REFUNDED10", discount_value="10", usage_limit=5)
        client_mock, order, payload = self._prepare(coupon=coupon)
        coupon.refresh_from_db()
        used_before = coupon.used_count
        self._stub_fetch(client_mock, _fetched(order, status="refunded"))
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not match this order")
        self._assert_no_sale(order)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, used_before)
        audit = (
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
            )
            .order_by("-created_at")
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertEqual(audit.detail.get("reason"), "status_not_captured")

    def test_partially_refunded_status_is_refused_without_sale(self):
        # Net held is below the fetched amount bound to the order total, so
        # partially_refunded is not a provider confirmation either (#159 F1).
        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order, status="partially_refunded"))
        res = self._verify(payload)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Payment does not match this order")
        self._assert_no_sale(order)

    def test_deadlock_once_then_success_commits_exactly_one_sale(self):
        from orders.inventory import commit_order_sale as real_commit

        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order))
        attempts = []

        def flaky(candidate, **kwargs):
            attempts.append(candidate.pk)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected")
            return real_commit(candidate, **kwargs)

        with mock.patch.object(payment_views, "commit_order_sale", side_effect=flaky):
            res = self._verify(payload)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(attempts), 2)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self._case_product.refresh_from_db()
        self.assertEqual(self._case_product.variants.get().stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                reason=StockMovement.Reason.SALE, product=self._case_product
            ).count(),
            1,
        )

    def test_non_deadlock_operational_error_is_not_retried_at_endpoint(self):
        client_mock, order, payload = self._prepare()
        self._stub_fetch(client_mock, _fetched(order))
        with mock.patch.object(
            payment_views,
            "commit_order_sale",
            side_effect=OperationalError("connection refused"),
        ) as writer:
            with self.assertRaises(OperationalError):
                self._verify(payload)
        self.assertEqual(writer.call_count, 1)
        self._assert_no_sale(order)
