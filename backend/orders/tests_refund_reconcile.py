"""Durable in-flight refund evidence + reconciliation pins (#233).

Every oracle is a hand-written literal. The base (pre-fix) failures: the
attempt marker and ``reconcile_required`` did not exist, the sweep released a
possibly-moved reservation as ``reservation_expired``, a second reservation
passed admission, and no command could bind the provider's answer.
"""

import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone

from common.error_codes import ErrorCode
from common.models import AuditEvent
from common.testing import ApiTestCase, refund_answer
from orders.management.commands import reconcile_refund_attempts as command_module
from orders.models import Order, Refund
from orders.provider import (
    REFUND_ATTEMPT_NOTE,
    ProviderRefundNotFound,
    ProviderUnavailable,
    RefundRecord,
)
from orders.refunds import (
    RefundGatewayError,
    RefundRefused,
    execute_reservation,
    execute_reserved_refund,
    issue_refund,
    reserve_refund,
)
from orders.refunds import gateway as refund_gateway
from orders.refunds import service as refund_service

RECONCILE_MESSAGE = (
    "This order has a refund attempt whose gateway outcome is unknown; "
    "reconcile it before refunding again"
)
COMMAND = "orders.management.commands.reconcile_refund_attempts"


class _ListAdapter:
    """Records the listing calls; optionally raises like a real adapter."""

    def __init__(self, records=(), error=None):
        self.records = list(records)
        self.error = error
        self.calls = []

    def list_refunds_for_payment(self, payment_id):
        self.calls.append(payment_id)
        if self.error is not None:
            raise self.error
        return self.records


def _record(
    gateway_id,
    payment_id,
    amount_minor,
    status="processed",
    currency="INR",
    notes=None,
):
    return RefundRecord(
        id=gateway_id,
        payment_id=payment_id,
        amount_minor=amount_minor,
        currency=currency,
        status=status,
        raw={"notes": notes} if notes is not None else {},
    )


class RefundInFlightBase(ApiTestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "inflight-fin", "inflight-fin@example.com", "S3cure-Passphrase!"
        )

    def request_by(self):
        request = RequestFactory().post("/")
        request.user = self.staff
        return request

    def captured_order(self, total="900.00"):
        return Order.objects.create(
            user=self.staff,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal(total),
            paid_at=timezone.now(),
            razorpay_order_id=f"order_INF{Order.objects.count() + 1}",
            razorpay_payment_id=f"pay_INF{Order.objects.count() + 1}",
        )

    def reserved(self, order, *, amount="300.00", key="inflight-1"):
        return reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal(amount),
            reason="inflight pin",
            idempotency_key=key,
        ).refund

    def reconcile_row(self, order, *, amount="300.00", marker_age=3600):
        return Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="possibly moved",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
            gateway_attempted_at=timezone.now() - timedelta(seconds=marker_age),
            actor=self.staff,
        )

    def lapse(self, refund):
        Refund.objects.filter(pk=refund.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )


@tag("orders")
class AttemptEvidenceTests(RefundInFlightBase):
    def test_marker_is_committed_before_the_gateway_call(self):
        order = self.captured_order()
        seen = {}

        def fake_gateway(**kwargs):
            row = Refund.objects.get(order=order)
            seen["marker"] = row.gateway_attempted_at
            return refund_answer("rfnd_M1")

        with mock.patch.object(
            refund_gateway, "refund_payment", side_effect=fake_gateway
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                amount=Decimal("100.00"),
                reason="marker pin",
                idempotency_key="marker-1",
                source="test",
            )
        self.assertIsNotNone(seen["marker"])
        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_M1")

    def test_crash_after_call_sweeps_to_reconcile_required_and_blocks_next(self):
        order = self.captured_order()
        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            side_effect=RefundGatewayError("timeout"),
        ):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("300.00"),
                    reason="crash pin",
                    idempotency_key="crash-1",
                    source="test",
                )
        row = Refund.objects.get(idempotency_key="crash-1")
        self.assertEqual(row.status, "pending")
        self.assertIsNotNone(row.gateway_attempted_at)
        self.lapse(row)

        call_command("sweep_refund_reservations", stdout=StringIO())

        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertEqual(row.failure_code, "reconcile_required")

        with mock.patch.object(refund_gateway, "refund_payment") as gateway:
            with self.assertRaises(RefundRefused) as caught:
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("100.00"),
                    reason="second move pin",
                    idempotency_key="crash-2",
                    source="test",
                )
        self.assertEqual(caught.exception.message, RECONCILE_MESSAGE)
        self.assertEqual(caught.exception.code, "conflict")
        gateway.assert_not_called()

    def test_unattempted_lapse_keeps_reservation_expired_and_does_not_block(self):
        order = self.captured_order()
        row = self.reserved(order, key="plain-1")
        self.assertIsNone(row.gateway_attempted_at)
        self.lapse(row)

        call_command("sweep_refund_reservations", stdout=StringIO())

        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertEqual(row.failure_code, "reservation_expired")
        second = self.reserved(order, amount="100.00", key="plain-2")
        self.assertEqual(second.status, "pending")

    def test_sweep_dry_run_reports_codes_and_writes_nothing(self):
        order = self.captured_order()
        attempted = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="attempted",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            gateway_attempted_at=timezone.now() - timedelta(minutes=30),
            reserved_until=timezone.now() - timedelta(seconds=1),
            actor=self.staff,
        )
        plain = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="plain",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() - timedelta(seconds=1),
            actor=self.staff,
        )

        out = StringIO()
        call_command("sweep_refund_reservations", "--dry-run", stdout=out)

        output = out.getvalue()
        self.assertIn(f"would sweep refund {attempted.pk}", output)
        self.assertIn("reconcile_required", output)
        self.assertIn(f"would sweep refund {plain.pk}", output)
        self.assertIn("reservation_expired", output)
        self.assertEqual(
            Refund.objects.filter(
                pk__in=[attempted.pk, plain.pk], status="pending"
            ).count(),
            2,
        )

    def test_retry_after_unverified_lookup_keeps_attempt_evidence(self):
        order = self.captured_order()
        row = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="possibly moved",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
            gateway_attempted_at=timezone.now() - timedelta(hours=1),
            idempotency_key="keep-1",
            actor=self.staff,
        )

        class _NotFound:
            def fetch_refund(self, payment_id, refund_id):
                raise ProviderRefundNotFound(refund_id)

        # The retry reopens the row (provider lookup with no gateway id is
        # NotFound by construction) and then dies before the next attempt.
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=_NotFound()
        ):
            with mock.patch.object(
                refund_service,
                "execute_reservation",
                side_effect=RuntimeError("process died"),
            ):
                with self.assertRaises(RuntimeError):
                    issue_refund(
                        self.request_by(),
                        order_id=order.pk,
                        amount=Decimal("300.00"),
                        reason=row.reason,
                        idempotency_key="keep-1",
                        source="test",
                    )

        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertIsNotNone(row.gateway_attempted_at)
        self.lapse(row)
        call_command("sweep_refund_reservations", stdout=StringIO())
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        with self.assertRaises(RefundRefused):
            self.reserved(order, amount="100.00", key="keep-2")

    def test_gateway_is_not_called_when_the_row_left_pending_first(self):
        order = self.captured_order()
        reservation = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("300.00"),
            reason="stale pin",
            idempotency_key="stale-1",
        )
        self.lapse(reservation.refund)
        call_command("sweep_refund_reservations", stdout=StringIO())

        with mock.patch.object(refund_gateway, "refund_payment") as gateway:
            with self.assertRaises(RefundRefused) as caught:
                execute_reservation(
                    reservation, self.request_by(), source="test", on_settled=None
                )
        self.assertEqual(
            caught.exception.message,
            "The refund reservation changed before it was sent; the gateway was not "
            "called. Check the refund, then retry.",
        )
        self.assertEqual(caught.exception.cause, ErrorCode.REQUEST_IN_PROGRESS)
        gateway.assert_not_called()
        row = Refund.objects.get(pk=reservation.refund.pk)
        self.assertEqual(row.failure_code, "reservation_expired")
        self.assertIsNone(row.gateway_attempted_at)

    def test_worker_readmission_is_refused_while_an_attempt_is_unresolved(self):
        order = self.captured_order()
        self.reconcile_row(order)
        pending = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="worker pin",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=5),
            actor=self.staff,
        )
        with mock.patch.object(refund_gateway, "refund_payment") as gateway:
            with self.assertRaises(RefundRefused) as caught:
                execute_reserved_refund(
                    self.request_by(), refund_id=pending.pk, source="test"
                )
        self.assertEqual(caught.exception.message, RECONCILE_MESSAGE)
        self.assertEqual(caught.exception.cause, ErrorCode.REFUND_PENDING)
        gateway.assert_not_called()


@tag("orders")
class ReconcileCommandTests(RefundInFlightBase):
    def run_command(self, adapter, *args):
        out = StringIO()
        with mock.patch.object(
            command_module, "get_provider_adapter", return_value=adapter
        ):
            call_command("reconcile_refund_attempts", *args, stdout=out)
        return out.getvalue()

    def attempt_note(self, row):
        return f"refund-{row.pk}-order-{row.order_id}"

    def noted(self, gateway_id, order, row, amount_minor=30000, **kwargs):
        return _record(
            gateway_id,
            order.razorpay_payment_id,
            amount_minor,
            notes={REFUND_ATTEMPT_NOTE: self.attempt_note(row)},
            **kwargs,
        )

    def test_unique_processed_match_is_bound_and_settled(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter([self.noted("rfnd_R1", order, row)])

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_R1")
        self.assertIsNone(row.reserved_until)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))
        self.assertEqual(adapter.calls, [order.razorpay_payment_id])
        self.assertIn("adopted gateway refund rfnd_R1", output)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order, event_type="payment.refund_reconcile_adopted"
            ).count(),
            1,
        )

    def test_amount_match_without_attempt_note_is_never_adopted(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter(
            [_record("rfnd_LEGACY", order.razorpay_payment_id, 30000)]
        )

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIsNone(row.gateway_refund_id)
        self.assertIn("has no attempt note", output)
        self.assertFalse(
            AuditEvent.objects.filter(
                order=order, event_type="payment.refund_reconcile_verified_absent"
            ).exists()
        )

    def test_unreadable_refund_is_not_treated_as_absent(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        # No amount, no note: it cannot be excluded as this attempt's refund.
        adapter = _ListAdapter([_record("rfnd_BLANK", order.razorpay_payment_id, None)])

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIn("cannot be excluded", output)

    def test_refund_with_another_attempt_note_is_excluded(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter(
            [
                _record(
                    "rfnd_OTHER_ATTEMPT",
                    order.razorpay_payment_id,
                    30000,
                    notes={REFUND_ATTEMPT_NOTE: "refund-999-order-1"},
                )
            ]
        )

        self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order, event_type="payment.refund_reconcile_verified_absent"
            ).count(),
            1,
        )

    def test_retry_during_listing_is_not_proven_absent(self):
        # Gate-audit pin: a same-key retry that attempts again WHILE the
        # provider listing is in flight (marker moves, lapses, sweeps back
        # to reconcile_required) must not be proven absent by the stale
        # snapshot taken before that attempt.
        for new_marker_age in (7200, 0):
            with self.subTest(new_marker_age=new_marker_age):
                order = self.captured_order()
                row = self.reconcile_row(order)

                class _RetryingAdapter:
                    def list_refunds_for_payment(
                        self, payment_id, row=row, new_marker_age=new_marker_age
                    ):
                        Refund.objects.filter(pk=row.pk).update(
                            gateway_attempted_at=timezone.now()
                            - timedelta(seconds=new_marker_age)
                        )
                        return []

                out = StringIO()
                with mock.patch.object(
                    command_module,
                    "get_provider_adapter",
                    return_value=_RetryingAdapter(),
                ):
                    call_command(
                        "reconcile_refund_attempts",
                        "--order",
                        str(order.pk),
                        stdout=out,
                    )

                row.refresh_from_db()
                self.assertIsNone(row.reconciled_absent_at)
                self.assertEqual(row.failure_code, "reconcile_required")
                self.assertTrue(Refund.unresolved_attempts(order).exists())
                self.assertFalse(
                    AuditEvent.objects.filter(
                        order=order,
                        event_type="payment.refund_reconcile_verified_absent",
                    ).exists()
                )
                self.assertIn("row changed concurrently; skipped", out.getvalue())

    def test_verified_absence_records_proof_and_clears_the_block(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter([])

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIsNotNone(row.reconciled_absent_at)
        self.assertFalse(Refund.unresolved_attempts(order).exists())
        self.assertIn("admission block cleared", output)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order,
                event_type="payment.refund_reconcile_verified_absent",
            ).count(),
            1,
        )
        # The FAILED row deducts nothing, so the balance is free again.
        second = self.reserved(order, amount="100.00", key="other-key")
        self.assertEqual(second.status, "pending")

    def test_two_verified_absent_attempts_do_not_block_each_other(self):
        order = self.captured_order()
        first = self.reconcile_row(order, amount="200.00")
        second = self.reconcile_row(order, amount="300.00")

        self.run_command(_ListAdapter([]))

        for row in (first, second):
            row.refresh_from_db()
            self.assertIsNotNone(row.reconciled_absent_at)
        self.assertFalse(Refund.unresolved_attempts(order).exists())
        third = self.reserved(order, amount="100.00", key="after-both")
        self.assertEqual(third.status, "pending")

    def test_same_key_retry_after_verified_absence_reissues_and_settles(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        row.idempotency_key = "inflight-retry"
        row.save(update_fields=["idempotency_key"])
        self.run_command(_ListAdapter([]))

        class _RetryAdapter:
            def __init__(self):
                self.fetch_calls = []
                self.create_calls = []

            def fetch_refund(self, payment_id, refund_id):
                self.fetch_calls.append((payment_id, refund_id))
                raise ProviderRefundNotFound(refund_id)

            def list_refunds_for_payment(self, payment_id):
                return []

            def create_refund(self, payment_id, amount_minor, idempotency_key):
                self.create_calls.append((payment_id, amount_minor, idempotency_key))
                return refund_answer("rfnd_REISSUED")

        adapter = _RetryAdapter()
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                amount=Decimal("300.00"),
                reason=row.reason,
                idempotency_key="inflight-retry",
                source="test",
            )
        self.assertEqual(adapter.fetch_calls, [(order.razorpay_payment_id, None)])
        self.assertEqual(
            adapter.create_calls,
            [(order.razorpay_payment_id, 30000, f"refund-{row.pk}-order-{order.pk}")],
        )
        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_REISSUED")
        row.refresh_from_db()
        self.assertIsNone(row.reconciled_absent_at)  # a retry invalidated it

    def test_verified_absent_retry_never_claims_another_attempts_echo(self):
        order = self.captured_order()
        attempt = self.reconcile_row(order, amount="100.00")
        Refund.objects.filter(pk=attempt.pk).update(idempotency_key="a-key")
        sweep_stamp = timezone.now()
        Refund.objects.filter(pk=attempt.pk).update(updated_at=sweep_stamp)
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="provider refund rfnd_B reported by webhook",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_B",
            actor=self.staff,
        )
        Refund.objects.filter(pk=echo.pk).update(created_at=sweep_stamp)

        # The listing proves B is another attempt (its own note) and A absent.
        self.run_command(
            _ListAdapter(
                [
                    _record(
                        "rfnd_B",
                        order.razorpay_payment_id,
                        10000,
                        notes={REFUND_ATTEMPT_NOTE: "refund-999-order-1"},
                    )
                ]
            )
        )

        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.reconciled_absent_at)
        # The proof write must not move the sweep stamp the echo window reads.
        self.assertEqual(attempt.updated_at, sweep_stamp)

        class _Adapter:
            def __init__(self):
                self.fetch_calls = []
                self.create_calls = []

            def fetch_refund(self, payment_id, refund_id):
                self.fetch_calls.append((payment_id, refund_id))
                if refund_id == "rfnd_B":
                    return _record("rfnd_B", payment_id, 10000)
                raise ProviderRefundNotFound(refund_id)

            def list_refunds_for_payment(self, payment_id):
                return []

            def create_refund(self, payment_id, amount_minor, idempotency_key):
                self.create_calls.append((payment_id, amount_minor, idempotency_key))
                return refund_answer("rfnd_A_NEW")

        adapter = _Adapter()
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                amount=Decimal("100.00"),
                reason=attempt.reason,
                idempotency_key="a-key",
                source="test",
            )
        self.assertEqual(adapter.fetch_calls, [(order.razorpay_payment_id, None)])
        self.assertEqual(
            adapter.create_calls,
            [
                (
                    order.razorpay_payment_id,
                    10000,
                    f"refund-{attempt.pk}-order-{order.pk}",
                )
            ],
        )
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_A_NEW")
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")
        self.assertEqual(echo.gateway_refund_id, "rfnd_B")

    def test_verified_absent_attempt_does_not_block_no_refund_return_path(self):
        from orders.models import ReturnRequest
        from orders.returns import refund_due_for_return

        # Resolved (proof present) at zero settled balance: no refund due.
        order = self.captured_order(total="100.00")
        ret = ReturnRequest.objects.create(order=order, reason_code="damaged")
        proven = self.reconcile_row(order, amount="100.00")
        Refund.objects.filter(pk=proven.pk).update(
            idempotency_key=f"return-request-{ret.pk}",
            reconciled_absent_at=timezone.now(),
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="staff full refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_FULL",
            idempotency_key="staff-full",
            actor=self.staff,
        )
        self.assertFalse(refund_due_for_return(ret))

        # Unresolved counterpart (no proof) still forces the refund path.
        order2 = self.captured_order(total="100.00")
        ret2 = ReturnRequest.objects.create(order=order2, reason_code="damaged")
        unresolved = self.reconcile_row(order2, amount="100.00")
        Refund.objects.filter(pk=unresolved.pk).update(
            idempotency_key=f"return-request-{ret2.pk}"
        )
        Refund.objects.create(
            order=order2,
            amount=Decimal("100.00"),
            reason="staff full refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_FULL2",
            idempotency_key="staff-full-2",
            actor=self.staff,
        )
        self.assertTrue(refund_due_for_return(ret2))

    def test_absence_grace_boundary_is_exact(self):
        # Default RAZORPAY_TIMEOUT is 10s, so the grace window is 70s
        # (10 + 60), written here as a literal on purpose. `now` is frozen
        # inside the command so the boundary cannot drift with test load.
        fixed_now = timezone.now()
        for age, blocked in ((69, True), (71, False)):
            with self.subTest(age=age):
                order = self.captured_order()
                row = self.reconcile_row(order)
                Refund.objects.filter(pk=row.pk).update(
                    gateway_attempted_at=fixed_now - timedelta(seconds=age)
                )
                out = StringIO()
                with mock.patch.object(
                    command_module,
                    "get_provider_adapter",
                    return_value=_ListAdapter([]),
                ):
                    with mock.patch.object(timezone, "now", return_value=fixed_now):
                        call_command(
                            "reconcile_refund_attempts",
                            "--order",
                            str(order.pk),
                            stdout=out,
                        )
                output = out.getvalue()
                row.refresh_from_db()
                self.assertEqual(row.failure_code, "reconcile_required")
                audit = AuditEvent.objects.filter(
                    order=order,
                    event_type="payment.refund_reconcile_verified_absent",
                ).exists()
                if blocked:
                    self.assertIn("absence grace", output)
                    self.assertFalse(audit)
                    self.assertIsNone(row.reconciled_absent_at)
                else:
                    self.assertNotIn("absence grace", output)
                    self.assertTrue(audit)
                    self.assertIsNotNone(row.reconciled_absent_at)

    def test_bound_unnoted_refund_of_a_different_amount_does_not_block(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="older local refund, no note",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OLD",
            actor=self.staff,
        )
        adapter = _ListAdapter(
            [
                _record("rfnd_OLD", order.razorpay_payment_id, 10000),
                self.noted("rfnd_R1", order, row),
            ]
        )

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_R1")
        self.assertIn("adopted gateway refund rfnd_R1", output)

    def test_bound_unnoted_refund_of_a_different_amount_allows_absence(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="older local refund, no note",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OLD",
            actor=self.staff,
        )
        adapter = _ListAdapter([_record("rfnd_OLD", order.razorpay_payment_id, 10000)])

        self.run_command(adapter)

        row.refresh_from_db()
        self.assertIsNotNone(row.reconciled_absent_at)

    def test_multiple_attributable_matches_stay_blocked(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter(
            [
                self.noted("rfnd_A", order, row),
                self.noted("rfnd_B", order, row),
            ]
        )

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIn("2 attributable gateway refund(s)", output)

    def test_non_processed_match_stays_blocked(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter([self.noted("rfnd_P", order, row, status="on_hold")])

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIn("'on_hold'; operator review", output)

    def test_match_bound_to_another_row_is_ambiguity_not_absence(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="another attempt's refund",
            kind=Refund.Kind.PARTIAL,
            idempotency_key="another-attempt",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_R1",
            actor=self.staff,
        )
        adapter = _ListAdapter([self.noted("rfnd_R1", order, row)])

        output = self.run_command(adapter)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIn("already bound to another row", output)

    def test_adapter_without_listing_fails_closed(self):
        order = self.captured_order()
        row = self.reconcile_row(order)

        class _NoList:
            pass

        with self.assertRaises(CommandError) as caught:
            self.run_command(_NoList())

        self.assertIn("cannot list refunds for a payment", str(caught.exception))
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")

    def test_listing_outage_aborts_and_changes_nothing(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter(error=ProviderUnavailable("socket timeout"))

        with self.assertRaises(CommandError) as caught:
            self.run_command(adapter)

        self.assertIn("gateway refund listing failed", str(caught.exception))
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")

    def test_dry_run_reports_without_writing(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter([self.noted("rfnd_R1", order, row)])

        output = self.run_command(adapter, "--dry-run")

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIsNone(row.gateway_refund_id)
        self.assertIn("would adopt gateway refund rfnd_R1", output)

    def test_other_payments_refund_is_not_a_match(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        adapter = _ListAdapter([_record("rfnd_OTHER", "pay_OTHER", 30000)])

        self.run_command(adapter)

        row.refresh_from_db()
        # Not this payment's refund: the complete listing proves absence.
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertIsNotNone(row.reconciled_absent_at)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=order, event_type="payment.refund_reconcile_verified_absent"
            ).count(),
            1,
        )


@tag("orders")
class SweepVersusInFlightRaceTests(TransactionTestCase):
    """PG row-lock proof: a marker committed before the call is never swept
    away as ``reservation_expired`` while the call is still in flight."""

    reset_sequences = True

    def setUp(self):
        self.staff = User.objects.create_user(
            "race-fin", "race-fin@example.com", "S3cure-Passphrase!"
        )
        self.order = Order.objects.create(
            user=self.staff,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("900.00"),
            paid_at=timezone.now(),
            razorpay_order_id="order_RACE1",
            razorpay_payment_id="pay_RACE1",
        )
        self.request = RequestFactory().post("/")
        self.request.user = self.staff

    def test_sweep_during_an_in_flight_call_records_reconcile_required(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock proof")
        reservation = reserve_refund(
            self.request,
            order_id=self.order.pk,
            amount=Decimal("300.00"),
            reason="race pin",
            idempotency_key="race-1",
        )
        Refund.objects.filter(pk=reservation.refund.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        in_call = threading.Event()
        swept = threading.Event()
        observed = {}
        errors = []

        def fake_gateway(**kwargs):
            in_call.set()
            if not swept.wait(timeout=20):
                raise AssertionError("sweep did not run")
            row = Refund.objects.get(pk=reservation.refund.pk)
            observed["failure_code"] = row.failure_code
            return refund_answer("rfnd_RACE1")

        def run():
            try:
                with mock.patch.object(
                    refund_gateway, "refund_payment", side_effect=fake_gateway
                ):
                    execute_reservation(
                        reservation, self.request, source="test", on_settled=None
                    )
            except Exception as exc:  # noqa: BLE001 -- asserted below
                errors.append(repr(exc))
            finally:
                connection.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(in_call.wait(timeout=20))
        call_command("sweep_refund_reservations", stdout=StringIO())
        swept.set()
        thread.join(timeout=30)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(observed["failure_code"], "reconcile_required")
        row = Refund.objects.get(pk=reservation.refund.pk)
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_RACE1")
