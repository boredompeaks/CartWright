"""PR356-r4/r5: recovery of a refund attempt after the claim commit.

Two shapes the r4 audit found left a committed claim stuck:
* the attempt-evidence UPDATE timed out after the claim committed, so the
  retry saw a live claim and returned success with no refund;
* the settle-timeout marker (provider id on a PENDING row) was consumable
  only by the worker entry, so a same-key operator retry got 409.

r5 adds the two conformance pins around that marker: a changed reason is a
fingerprint conflict (SC-3.7), and the enqueue-only held path never claims it
because it cannot hand the claim to the worker.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.db.models import QuerySet
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone

from orders.models import Order, Refund
from orders.refunds import (
    RefundRefused,
    execute_reserved_refund,
    issue_refund,
    reserve_refund,
)
from orders.refunds import settlement as refund_settlement
from orders.tests_held_auto_refund import COUNTING_ADAPTER, CountingAdapter

REQUEST = SimpleNamespace(user=None)
TIMEOUT = "canceling statement due to statement timeout"


@tag("orders")
class RefundMarkerRecoveryTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        CountingAdapter.reset()
        user = get_user_model().objects.create_user(
            "r4-buyer", "r4@example.com", "S3cure-Passphrase!"
        )
        self.order = Order.objects.create(
            user=user,
            full_name="Probe Buyer",
            phone="9876543210",
            address="12 Probe Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_status="captured",
            razorpay_payment_id="pay_TEST9",
            razorpay_order_id="order_TEST9PROBE",
            paid_at=timezone.now(),
        )
        self.key = f"held-capture-{self.order.pk}-pay_TEST9"

    def _reserve(self, reason="damaged item"):
        return reserve_refund(
            REQUEST,
            order_id=self.order.pk,
            amount=Decimal("1200.50"),
            reason=reason,
            idempotency_key=self.key,
        ).refund

    def _mark(self, refund):
        """Force one settle timeout, leaving the provider id marker behind."""

        def timeout_once(*args, **kwargs):
            raise OperationalError(TIMEOUT)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            with patch.object(refund_settlement, "settle_refund", timeout_once):
                with self.assertRaises(OperationalError):
                    execute_reserved_refund(REQUEST, refund_id=refund.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertIsNone(refund.claim_token)

    def test_an_attempt_evidence_timeout_releases_the_claim_and_the_retry_refunds(
        self,
    ):
        refund = self._reserve()
        real_update = QuerySet.update

        def flaky_update(queryset, **kwargs):
            if "gateway_attempted_at" in kwargs:
                raise OperationalError(TIMEOUT)
            return real_update(queryset, **kwargs)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            with patch.object(QuerySet, "update", flaky_update):
                with self.assertRaises(OperationalError):
                    execute_reserved_refund(REQUEST, refund_id=refund.pk)
            refund.refresh_from_db()
            # No provider call left the process, so the claim must not block
            # the retry until its lease lapses.
            self.assertIsNone(refund.claim_token)
            self.assertEqual(refund.status, Refund.Status.PENDING)
            retry = execute_reserved_refund(REQUEST, refund_id=refund.pk)

        self.assertIsNotNone(retry, "the retry must issue, not no-op")
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_a_same_key_operator_retry_settles_the_marker_without_a_second_call(
        self,
    ):
        refund = self._reserve()
        self._mark(refund)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            try:
                receipt = issue_refund(
                    REQUEST,
                    order_id=self.order.pk,
                    amount=Decimal("1200.50"),
                    # Same fingerprint (amount, reason): the retry finishes the
                    # settlement the marker records. Surrounding whitespace is
                    # not a fingerprint change (issue_refund strips).
                    reason="  damaged item  ",
                    idempotency_key=self.key,
                )
            except RefundRefused as exc:
                self.fail(
                    "the same-key operator retry was refused after the marker: "
                    f"{exc.code}"
                )

        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertEqual(receipt.refund.pk, refund.pk)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_a_same_key_retry_with_a_changed_reason_is_a_fingerprint_conflict(
        self,
    ):
        # task: PR356-r5 -- SC-3.7 fingerprints a refund key on
        # (amount, reason, line allocation). A settlement timeout must not turn
        # a different operator request into a success for the original one.
        refund = self._reserve(reason="damaged item")
        self._mark(refund)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            with self.assertRaises(RefundRefused) as caught:
                issue_refund(
                    REQUEST,
                    order_id=self.order.pk,
                    amount=Decimal("1200.50"),
                    reason="duplicate charge",
                    idempotency_key=self.key,
                )
            self.assertEqual(caught.exception.code, "conflict")
            self.assertIn("different reason", caught.exception.message)
            # Nothing moved and nothing was settled under the changed request:
            # the marker is still there for the matching retry.
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.PENDING)
            self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
            self.assertIsNone(refund.claim_token)
            self.assertEqual(refund.reason, "damaged item")
            self.assertEqual(len(CountingAdapter.create_calls()), 1)

            receipt = issue_refund(
                REQUEST,
                order_id=self.order.pk,
                amount=Decimal("1200.50"),
                reason="damaged item",
                idempotency_key=self.key,
            )
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.pk, refund.pk)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_a_live_claim_on_the_marker_is_still_an_honest_conflict(self):
        refund = self._reserve()
        self._mark(refund)
        Refund.objects.filter(pk=refund.pk).update(claim_token="another-writer")

        with self.assertRaises(RefundRefused) as caught:
            issue_refund(
                REQUEST,
                order_id=self.order.pk,
                amount=Decimal("1200.50"),
                reason="damaged item",
                idempotency_key=self.key,
            )
        self.assertEqual(caught.exception.code, "conflict")

    def test_the_enqueue_only_held_path_never_claims_the_marker(self):
        # task: PR356-r5 -- the held hook/heal reserves DB-only and enqueues
        # the worker; it cannot transfer a claim, so it must not take one. A
        # claim taken here is discarded, the worker then refuses the row, and
        # the paid refund waits for lease expiry or reconciliation.
        from orders.held_auto_refund import _reserve_held_intent
        from orders.held_refund_worker import REASON, execute_held_capture_refund

        refund = reserve_refund(
            REQUEST,
            order_id=self.order.pk,
            amount=Decimal("1200.50"),
            reason=REASON,
            idempotency_key=self.key,
        ).refund
        self._mark(refund)

        reservation = _reserve_held_intent(self.order.pk, "pay_TEST9")
        self.assertFalse(reservation.replayed)
        refund.refresh_from_db()
        # Base: the enqueue-only reserve claims and discards the marker.
        self.assertIsNone(refund.claim_token)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            execute_held_capture_refund(self.order.pk, "pay_TEST9")

        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
