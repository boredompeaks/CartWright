"""Recovering a refund whose gateway outcome is unknown, within minutes.

The sweep runs every few minutes, so what it leaves behind has to survive a
slow first call, a provider that still holds the idempotency key, and a
delivery that arrives after it.
"""

import threading
from decimal import Decimal
from io import StringIO
from unittest import mock

import razorpay
from django.core import mail
from django.core.cache import caches
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings, tag

from common.notifications import drain_notifications
from orders.management.commands import sweep_refund_reservations as sweep_command
from orders.models import Refund
from orders.provider import (
    REFUND_ATTEMPT_NOTE,
    ProviderRefundRefused,
    ProviderUnavailable,
    RazorpayAdapter,
)
from orders.refunds import (
    RefundGatewayError,
    RefundRefused,
    issue_refund,
    transition_refund,
)
from orders.refunds import gateway as refund_gateway
from orders.tests_refund_reconcile import RefundInFlightBase
from orders.tests_webhooks import WEBHOOK_SECRET, WebhookTestCase

IN_PROGRESS = "Another request with the same idempotency key is still in progress."
ALREADY_USED = (
    "Different request with the same idempotency key has already been processed."
)
STAFF = "finance@example.com"


class _Recovery:
    """Scenario steps, shared by the rollback and the real-commit cases."""

    def refund(self, order, *, amount="600.00", key="lost-1"):
        return issue_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal(amount),
            reason="damaged",
            idempotency_key=key,
            source="test",
        )

    def timed_out(self, order, **kwargs):
        with mock.patch.object(
            refund_gateway, "refund_payment", side_effect=RefundGatewayError("timeout")
        ):
            with self.assertRaises(RefundGatewayError):
                self.refund(order, **kwargs)
        return Refund.objects.get(
            order=order, idempotency_key=kwargs.get("key", "lost-1")
        )

    def sweep(self, *args):
        call_command("sweep_refund_reservations", *args, stdout=StringIO())

    def swept(self, order, **kwargs):
        row = self.timed_out(order, **kwargs)
        self.lapse(row)
        self.sweep()
        row.refresh_from_db()
        return row


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class LateDeliveryTests(_Recovery, RefundInFlightBase, WebhookTestCase):
    def delivery(self, order, *, note, amount_minor=60000, gateway_id="rfnd_LATE1"):
        entity = {
            "id": gateway_id,
            "payment_id": order.razorpay_payment_id,
            "amount": amount_minor,
            "currency": "INR",
            "status": "processed",
            "notes": [] if note is None else {REFUND_ATTEMPT_NOTE: note},
        }
        response = self.deliver(
            {"event": "refund.processed", "payload": {"refund": {"entity": entity}}},
            event_id=f"evt_{gateway_id}",
        )
        self.assertEqual(response.status_code, 200)

    def test_delivery_after_the_sweep_settles_the_row_its_note_names(self):
        order = self.captured_order()
        row = self.swept(order)

        self.delivery(order, note=refund_gateway.gateway_refund_key(row))

        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_LATE1")
        self.assertIsNone(row.failure_code)
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        with mock.patch.object(refund_gateway, "refund_payment") as gateway:
            self.assertTrue(self.refund(order).replayed)
            gateway.assert_not_called()

    def test_delivery_that_does_not_name_the_swept_row_leaves_it_unresolved(self):
        order = self.captured_order()
        row = self.swept(order, amount="300.00")
        cases = {
            "rfnd_NONOTE": (None, 30000),
            "rfnd_OTHER": ("refund-0-order-0", 30000),
            "rfnd_AMOUNT": (refund_gateway.gateway_refund_key(row), 10000),
        }
        for gateway_id, (note, amount_minor) in cases.items():
            with self.subTest(gateway_id=gateway_id):
                self.delivery(
                    order, note=note, amount_minor=amount_minor, gateway_id=gateway_id
                )
                row.refresh_from_db()
                self.assertEqual(row.status, "failed")
                self.assertIsNone(row.gateway_refund_id)
                echo = Refund.objects.get(gateway_refund_id=gateway_id)
                self.assertIsNone(echo.idempotency_key)

    def test_delivery_does_not_take_a_row_the_provider_refused(self):
        order = self.captured_order()
        row = self.swept(order)
        transition_refund(
            row,
            Refund.Status.PENDING,
            expected_from=Refund.Status.FAILED,
            attestation="expired_reopen_verified",
        )
        transition_refund(
            row,
            Refund.Status.FAILED,
            expected_from=Refund.Status.PENDING,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )

        self.delivery(order, note=refund_gateway.gateway_refund_key(row))

        row.refresh_from_db()
        self.assertEqual(row.status, "failed")


@tag("orders")
class ProviderKeyConflictTests(_Recovery, RefundInFlightBase):
    def refused_with(self, message):
        with mock.patch.object(razorpay, "Client") as client:
            client.return_value.refund.create.side_effect = (
                razorpay.errors.BadRequestError(message)
            )
            with self.assertRaises(
                (ProviderRefundRefused, ProviderUnavailable)
            ) as caught:
                RazorpayAdapter().create_refund("pay_X", 100, "refund-1-order-1")
        return type(caught.exception)

    def test_a_conflict_about_the_key_is_not_a_refusal(self):
        self.assertIs(self.refused_with(IN_PROGRESS), ProviderUnavailable)
        self.assertIs(self.refused_with(ALREADY_USED), ProviderUnavailable)
        self.assertIs(
            self.refused_with("The payment has been fully refunded already."),
            ProviderRefundRefused,
        )

    def test_retry_while_the_provider_still_holds_the_key_releases_nothing(self):
        order = self.captured_order()
        self.swept(order)

        with mock.patch.object(razorpay, "Client") as client:
            client.return_value.refund.create.side_effect = (
                razorpay.errors.BadRequestError(IN_PROGRESS)
            )
            with self.assertRaises(RefundGatewayError):
                self.refund(order)

        row = Refund.objects.get(order=order)
        self.assertEqual(row.status, "pending")
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))


@tag("orders")
@override_settings(ALERT_RECIPIENTS=STAFF)
class UnknownOutcomeAlertTests(_Recovery, RefundInFlightBase):
    def sweep(self, *args):
        try:
            super().sweep(*args)
        finally:
            drain_notifications()

    def test_staff_are_told_once_about_each_unknown_refund(self):
        order = self.captured_order()
        row = self.timed_out(order)
        self.lapse(row)

        self.sweep()
        self.sweep()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [STAFF])
        self.assertIn(
            f"order {order.pk}: refund {row.pk}, amount 600.00", mail.outbox[0].body
        )

    def test_a_later_batch_is_not_hidden_by_the_cooldown(self):
        for key in ("batch-1", "batch-2"):
            self.swept(self.captured_order(), key=key)

        self.assertEqual(len(mail.outbox), 2)

    def test_a_dry_run_or_a_refund_never_sent_tells_nobody(self):
        order = self.captured_order()
        self.lapse(self.timed_out(order, amount="300.00"))
        self.sweep("--dry-run")
        never_sent = self.captured_order()
        self.lapse(self.reserved(never_sent, key="unsent-1"))
        Refund.objects.filter(order=order).delete()

        self.sweep()

        self.assertEqual(mail.outbox, [])

    def test_a_failure_later_in_the_pass_still_reports_the_committed_rows(self):
        orders = [self.captured_order(), self.captured_order()]
        for number, order in enumerate(orders):
            self.lapse(self.timed_out(order, key=f"half-{number}"))
        calls = []

        def second_fails(row, *args, **kwargs):
            calls.append(row.pk)
            if len(calls) == 2:
                raise RuntimeError("database went away")
            return transition_refund(row, *args, **kwargs)

        with mock.patch.object(
            sweep_command, "transition_refund", side_effect=second_fails
        ):
            with self.assertRaises(CommandError):
                self.sweep()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"order {orders[0].pk}:", mail.outbox[0].body)
        self.assertNotIn(f"order {orders[1].pk}:", mail.outbox[0].body)


@tag("orders")
@override_settings(ALERT_RECIPIENTS=STAFF)
class SweepRaceTests(_Recovery, TransactionTestCase):
    request_by = RefundInFlightBase.request_by
    captured_order = RefundInFlightBase.captured_order
    lapse = RefundInFlightBase.lapse

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs two real connections and PostgreSQL row locks")
        RefundInFlightBase.setUp(self)
        caches["alerts"].clear()

    def start(self, target, errors):
        def run():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 -- asserted by the caller
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_retry_while_the_first_call_is_in_flight_moves_one_refund(self):
        """The provider answers the duplicate key with a conflict, never money."""
        order = self.captured_order()
        in_call, answer = threading.Event(), threading.Event()
        paid, errors = [], []

        def create(payload, **kwargs):
            if in_call.is_set():
                raise razorpay.errors.BadRequestError(IN_PROGRESS)
            in_call.set()
            answer.wait(timeout=20)
            paid.append(payload["amount"])
            return {"id": "rfnd_SLOW1", "status": "processed"}

        with mock.patch.object(razorpay, "Client") as client:
            client.return_value.payment.fetch_multiple_refund.return_value = {
                "items": []
            }
            client.return_value.refund.create.side_effect = create
            first = self.start(lambda: self.refund(order), errors)
            self.assertTrue(in_call.wait(timeout=20))
            row = Refund.objects.get(order=order)
            self.lapse(row)
            self.sweep()
            with self.assertRaises(RefundRefused):
                self.refund(order, amount="100.00", key="other-1")
            with self.assertRaises(RefundGatewayError):
                self.refund(order)
            self.assertEqual(order.refundable_remaining, Decimal("300.00"))
            answer.set()
            first.join(timeout=30)

        self.assertFalse(first.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(paid, [60000])
        row = Refund.objects.get(order=order)
        self.assertEqual(
            (row.status, row.gateway_refund_id), ("processed", "rfnd_SLOW1")
        )

    def test_overlapping_sweeps_record_and_report_each_row_once(self):
        order = self.captured_order()
        self.lapse(self.timed_out(order))
        both_selected = threading.Barrier(2)
        errors, outputs = [], [StringIO(), StringIO()]
        seen = threading.local()

        def wait_then_lock(*args, **kwargs):
            if not getattr(seen, "waited", False):
                seen.waited = True
                both_selected.wait(timeout=15)
            return real_lock(*args, **kwargs)

        real_lock = Refund.objects.select_for_update
        with mock.patch.object(
            Refund.objects, "select_for_update", side_effect=wait_then_lock
        ):
            threads = [
                self.start(
                    lambda out=out: call_command(
                        "sweep_refund_reservations", stdout=out
                    ),
                    errors,
                )
                for out in outputs
            ]
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(
            sorted(out.getvalue().count("swept refund ") for out in outputs), [0, 1]
        )
        drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            Refund.objects.get(order=order).failure_code, "reconcile_required"
        )
