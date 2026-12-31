"""A refund retried late, and a delivery that lands before the sweep.

Invariant: the provider is asked for a second refund only after its listing shows
none for the attempt, and every rupee it moved is in the ledger exactly once.
"""

import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import (
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
    tag,
)
from django.utils import timezone

from accounts.tests_api_keys import make_key, staff_user
from common import notifications
from common.backoff import repeat_due
from common.error_codes import ErrorCode
from common.models import AuditEvent
from common.notifications import drain_notifications
from orders import held_auto_refund, recorded_refunds
from orders.held_refund_worker import execute_held_capture_refund
from orders.management.commands import (
    reconcile_refund_attempts as reconcile_command,
)
from orders.models import Order, Refund
from orders.provider import (
    REFUND_ATTEMPT_NOTE,
    ProviderRefundNotFound,
    ProviderRefundRefused,
    ProviderUnavailable,
    RazorpayAdapter,
    RefundRecord,
)
from orders.refunds import (
    RESERVATION_TTL,
    ExpiredRowChanged,
    RefundGatewayError,
    RefundGatewayRefused,
    RefundRefused,
    execute_reserved_refund,
    key_limits,
    settlement,
)
from orders.refunds import gateway as refund_gateway
from orders.refunds.attribution import listed_attempt_refund
from orders.tests_refund_reconcile import RefundInFlightBase
from orders.tests_refund_recovery import STAFF, _Recovery
from orders.tests_webhooks import WEBHOOK_SECRET, WebhookTestCase


class Provider:
    """A gateway that pays every create: it has forgotten all idempotency keys."""

    def __init__(self):
        self.refunds = []
        self.creates = 0
        self.lose_response = False
        self.listing_error = None
        self.on_list = None

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        self.creates += 1
        record = self.pay(payment_id, amount_minor, note=idempotency_key)
        if self.lose_response:
            raise ProviderUnavailable("response lost")
        return record

    def pay(self, payment_id, amount_minor, *, note, status="processed"):
        record = RefundRecord(
            id=f"rfnd_P{len(self.refunds) + 1}",
            payment_id=payment_id,
            amount_minor=amount_minor,
            currency="INR",
            status=status,
            raw={"notes": {} if note is None else {REFUND_ATTEMPT_NOTE: note}},
        )
        self.refunds.append(record)
        return record

    def list_refunds_for_payment(self, payment_id):
        if self.on_list:
            self.on_list()
        if self.listing_error:
            raise self.listing_error
        return [r for r in self.refunds if r.payment_id == payment_id]

    def fetch_refund(self, payment_id, refund_id):
        for record in self.refunds:
            if record.id == refund_id:
                return record
        raise ProviderRefundNotFound(refund_id)


class _LateRetry(_Recovery):
    def install(self):
        self.provider = Provider()
        for module in (refund_gateway, reconcile_command):
            patcher = mock.patch.object(
                module, "get_provider_adapter", return_value=self.provider
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def lost(self, order, **kwargs):
        """An attempt the provider paid and never answered."""
        self.provider.lose_response = True
        with self.assertRaises(RefundGatewayError):
            self.refund(order, **kwargs)
        self.provider.lose_response = False
        return Refund.objects.get(
            order=order, idempotency_key=kwargs.get("key", "lost-1")
        )

    def lapsed_sweep(self, row):
        self.lapse(row)
        self.sweep()
        row.refresh_from_db()
        return row

    def delivery(self, order, record):
        entity = {
            "id": record.id,
            "payment_id": order.razorpay_payment_id,
            "amount": record.amount_minor,
            "currency": record.currency,
            "status": record.status,
            "notes": record.raw["notes"],
        }
        response = self.deliver(
            {"event": "refund.processed", "payload": {"refund": {"entity": entity}}},
            event_id=f"evt_{record.id}",
        )
        self.assertEqual(response.status_code, 200)

    def move_clock(self, by):
        """Let ``by`` pass for the rest of the test; audit rows are append-only."""
        real = timezone.now
        patcher = mock.patch.object(timezone, "now", lambda: real() + by)
        patcher.start()
        self.addCleanup(patcher.stop)

    def booked(self, order):
        """(rows, rupees the ledger counts as refunded)."""
        return (
            Refund.objects.filter(order=order).count(),
            Refund.refunded_total(order),
        )


class _Base(_LateRetry, RefundInFlightBase, WebhookTestCase):
    def setUp(self):
        super().setUp()
        self.install()


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class ResendTests(_Base):
    def test_a_late_retry_settles_from_the_listing_without_a_second_refund(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))

        receipt = self.refund(order)

        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_P1")
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))

    def test_an_unreadable_listing_sends_nothing_and_keeps_the_hold(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))
        attempted_at = row.gateway_attempted_at
        self.provider.listing_error = ProviderUnavailable("page cap")

        with self.assertRaises(RefundGatewayError):
            self.refund(order)

        row.refresh_from_db()
        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.gateway_attempted_at, attempted_at)
        with self.assertRaises(RefundRefused):
            self.refund(order, amount="400.00", key="other")

    def test_a_listed_refund_that_cannot_settle_the_attempt_sends_nothing(self):
        for change in (
            {"status": "failed"},
            {"amount_minor": 100},
            {"currency": "USD"},
            {"duplicate": True},
        ):
            with self.subTest(change):
                self.provider.refunds.clear()
                order = self.captured_order()
                row = self.lapsed_sweep(self.lost(order, key=f"k-{order.pk}"))
                paid = self.provider.refunds[0]
                if change.pop("duplicate", False):
                    self.provider.refunds.append(paid)
                self.provider.refunds[0] = RefundRecord(**{**vars(paid), **change})
                creates = self.provider.creates

                with self.assertRaises(RefundGatewayError):
                    self.refund(order, key=row.idempotency_key)

                self.assertEqual(self.provider.creates, creates)
                self.assertEqual(self.booked(order)[1], Decimal("0.00"))

    def test_a_refund_the_listing_does_not_name_is_sent(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order, amount="300.00"))
        payment = order.razorpay_payment_id
        self.provider.refunds.clear()
        self.provider.pay(payment, 10000, note=None)
        self.provider.pay(payment, 30000, note="refund-0-order-0")

        receipt = self.refund(order, amount="300.00")

        self.assertEqual(self.provider.creates, 2)
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_P3")

    def test_an_unnoted_refund_of_the_same_amount_sends_nothing(self):
        # A dashboard refund, or an adapter that lists but never writes the note.
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))
        self.provider.refunds.clear()
        self.provider.pay(order.razorpay_payment_id, 60000, note=None)

        with self.assertRaisesMessage(RefundGatewayError, "no attempt note"):
            self.refund(order)

        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(self.booked(order)[1], Decimal("0.00"))
        row.refresh_from_db()
        self.assertIsNone(row.gateway_refund_id)

    def test_an_unnoted_notification_is_not_adopted_by_a_retry(self):
        order = self.captured_order()
        row = self.lost(order)
        self.provider.refunds.clear()
        self.delivery(
            order, self.provider.pay(order.razorpay_payment_id, 60000, note=None)
        )
        self.lapsed_sweep(row)

        with self.assertRaisesMessage(RefundGatewayError, "no attempt note"):
            self.refund(order)

        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))
        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("failed", None))
        blocked = AuditEvent.objects.get(event_type="payment.refund_reopen_blocked")
        self.assertIsNotNone(blocked.actor)
        self.assertEqual(blocked.detail["refund_id"], row.pk)
        self.assertIn("rfnd_P1 carries no attempt note", blocked.detail["detail"])

    def test_a_notification_row_that_vanishes_during_the_check_settles_nothing(self):
        order = self.captured_order()
        row = self.lost(order)
        self.delivery(order, self.provider.refunds[0])
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapsed_sweep(row)
        fetch = self.provider.fetch_refund

        def vanishing(payment_id, refund_id):
            Refund.objects.filter(order=order, idempotency_key=None).delete()
            return fetch(payment_id, refund_id)

        self.provider.fetch_refund = vanishing

        with self.assertRaisesMessage(RefundGatewayError, "echo row vanished"):
            self.refund(order)

        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("failed", None))
        self.assertEqual(self.provider.creates, 1)

    def test_a_notification_naming_another_attempt_does_not_stop_the_retry(self):
        order = self.captured_order()
        row = self.lost(order, amount="300.00")
        self.provider.refunds.clear()
        foreign = self.provider.pay(
            order.razorpay_payment_id, 30000, note="refund-0-order-0"
        )
        self.delivery(order, foreign)
        self.lapsed_sweep(row)

        receipt = self.refund(order, amount="300.00")

        self.assertEqual(self.provider.creates, 2)
        self.assertNotEqual(receipt.refund.gateway_refund_id, foreign.id)
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))

    def test_money_paid_during_the_listing_cannot_unbook_the_attempt(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))

        def meanwhile():
            self.provider.on_list = None
            Refund.objects.create(
                order=order,
                amount=Decimal("300.00"),
                reason="reserved by another request",
                kind=Refund.Kind.PARTIAL,
                idempotency_key="other",
                reserved_until=timezone.now() + timedelta(minutes=9),
            )
            self.delivery(
                order, self.provider.pay(order.razorpay_payment_id, 20000, note=None)
            )

        self.provider.on_list = meanwhile

        self.refund(order)

        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(Refund.refunded_total(order), Decimal("800.00"))

    def test_an_unnoted_amount_is_compared_in_the_orders_currency(self):
        order = self.captured_order()
        row = self.lost(order)
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()
        self.provider.refunds[0] = RefundRecord(
            **{**vars(self.provider.refunds[0]), "amount_minor": 600}
            | {"currency": "JPY", "raw": {}}
        )

        with self.assertRaisesMessage(RefundGatewayError, "no attempt note"):
            listed_attempt_refund(order, row)

    def test_a_first_attempt_does_not_list(self):
        self.provider.listing_error = ProviderUnavailable("down")

        self.assertEqual(self.refund(self.captured_order()).refund.status, "processed")

    def test_the_worker_asks_before_resending_an_attempted_reservation(self):
        order = self.captured_order()
        row = self.lost(order)

        execute_reserved_refund(self.request_by(), refund_id=row.pk)

        self.assertEqual(self.provider.creates, 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("processed", "rfnd_P1"))

    def test_a_worker_that_cannot_list_releases_its_claim(self):
        order = self.captured_order()
        row = self.lost(order)
        self.provider.listing_error = ProviderUnavailable("down")

        with self.assertRaises(RefundGatewayError):
            execute_reserved_refund(self.request_by(), refund_id=row.pk)

        row.refresh_from_db()
        self.assertEqual((row.status, row.claim_token), ("pending", None))

    def test_a_death_between_the_listing_and_the_settle_is_recovered(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))
        with mock.patch.object(settlement, "settle_refund", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.refund(order)
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")

        self.lapsed_sweep(row)
        self.refund(order)

        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class RefusedRetryTests(_Base):
    def refuse_once(self):
        create = self.provider.create_refund

        def refused(*args):
            self.provider.create_refund = create
            raise ProviderRefundRefused("insufficient balance")

        self.provider.create_refund = refused

    def test_a_refused_refund_is_sent_again_without_a_listing(self):
        order = self.captured_order()
        self.refuse_once()
        with self.assertRaises(RefundGatewayRefused):
            self.refund(order)
        self.provider.list_refunds_for_payment = None

        receipt = self.refund(order)

        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))

    def test_the_held_worker_sends_the_rest_after_a_refusal(self):
        order = self.captured_order()
        self.refuse_once()
        execute_held_capture_refund(order.pk, order.razorpay_payment_id)
        row = Refund.objects.get(order=order)
        self.delivery(
            order, self.provider.pay(order.razorpay_payment_id, 45000, note=None)
        )

        execute_held_capture_refund(order.pk, order.razorpay_payment_id)

        row.refresh_from_db()
        self.assertEqual((row.status, row.amount), ("processed", Decimal("450.00")))
        self.assertEqual(self.booked(order), (2, Decimal("900.00")))

    def refused_resend(self):
        """Paid, answer lost, not yet listed, and the resend refused."""
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order, amount="300.00"))
        paid, self.provider.refunds = self.provider.refunds, []
        self.refuse_once()
        with self.assertRaises(RefundGatewayError) as raised:
            self.refund(order, amount="300.00")
        self.assertNotIsInstance(raised.exception, RefundGatewayRefused)
        self.provider.refunds = paid
        return order, row

    def test_a_refused_resend_does_not_forget_the_unanswered_send(self):
        order, row = self.refused_resend()
        self.lapsed_sweep(row)

        self.refund(order, amount="300.00")

        self.assertEqual(len(self.provider.refunds), 1)
        self.assertEqual(self.booked(order), (1, Decimal("300.00")))

    def test_an_attempt_refused_after_an_unanswered_send_stays_undecided(self):
        order, row = self.refused_resend()

        row = self.lapsed_sweep(row)

        self.assertEqual(row.failure_code, "reconcile_required")
        with self.assertRaisesMessage(RefundRefused, "outcome is unknown"):
            self.refund(order, amount="100.00", key="other")

    def test_a_refusal_does_not_close_an_attempt_sent_again_meanwhile(self):
        order = self.captured_order()
        create = self.provider.create_refund

        def refused_after_another_executor_sent(*args):
            self.provider.create_refund = create
            self.provider.lose_response = True
            with self.assertRaises(RefundGatewayError):
                execute_reserved_refund(
                    self.request_by(), refund_id=Refund.objects.get(order=order).pk
                )
            raise ProviderRefundRefused("insufficient balance")

        self.provider.create_refund = refused_after_another_executor_sent

        with self.assertRaises(RefundGatewayError):
            self.refund(order)

        self.assertEqual(Refund.objects.get(order=order).status, "pending")

    def test_a_send_is_not_made_on_an_outdated_view_of_earlier_sends(self):
        order = self.captured_order()
        row = self.lost(order)
        self.provider.refunds.clear()
        self.provider.on_list = lambda: Refund.objects.filter(pk=row.pk).update(
            gateway_attempted_at=timezone.now()
        )

        with self.assertRaisesMessage(RefundRefused, "was not called") as caught:
            execute_reserved_refund(self.request_by(), refund_id=row.pk)
        self.assertEqual(caught.exception.cause, ErrorCode.REQUEST_IN_PROGRESS)

        row.refresh_from_db()
        self.assertEqual((self.provider.creates, row.claim_token), (1, None))

    def test_an_unanswered_attempt_is_not_resized_and_sent(self):
        """A smaller amount would rule out the refund that may be its own."""
        order = self.captured_order()
        row = self.lost(order)
        self.provider.refunds[0] = RefundRecord(
            **{**vars(self.provider.refunds[0]), "raw": {"notes": {}}}
        )
        self.delivery(order, self.provider.refunds[0])

        with self.assertRaisesMessage(RefundRefused, "reconcile") as caught:
            execute_reserved_refund(self.request_by(), refund_id=row.pk)
        self.assertEqual(caught.exception.cause, ErrorCode.REFUND_PENDING)

        row.refresh_from_db()
        self.assertEqual(
            (self.provider.creates, row.amount, row.claim_token),
            (1, Decimal("600.00"), None),
        )


@tag("orders")
class HeldUndecidedTests(_Base):
    """A held refund the listing cannot decide stays open to the operator."""

    def tick(self):
        with mock.patch.object(
            held_auto_refund, "_enqueue", execute_held_capture_refund
        ):
            held_auto_refund.reconcile_held_capture_refunds()

    def unanswered(self):
        order = self.captured_order()
        self.provider.lose_response = True
        execute_held_capture_refund(order.pk, order.razorpay_payment_id)
        self.provider.lose_response = False
        return order, Refund.objects.get(order=order)

    def came_back_failed(self):
        self.provider.refunds[0] = RefundRecord(
            **{**vars(self.provider.refunds[0]), "status": "failed"}
        )

    def lapse_and_age(self, row):
        """The hold has lapsed and a resend is due."""
        self.lapse(row)
        Refund.objects.filter(pk=row.pk).update(
            gateway_attempted_at=timezone.now() - timedelta(hours=1)
        )

    def healed_then_recorded(self, row, *args):
        self.lapse_and_age(row)
        self.tick()
        row.refresh_from_db()
        self.assertEqual(
            (row.status, row.failure_code), ("failed", "reconcile_required")
        )
        call_command(
            "reconcile_refund_attempts",
            "--refund",
            str(row.pk),
            *args,
            stdout=StringIO(),
        )
        self.tick()
        row.refresh_from_db()
        self.assertEqual(self.provider.creates, 1)
        self.assertIsNotNone(row.gateway_attempted_at)

    def test_a_failed_refund_in_the_list_releases_the_attempt_by_itself(self):
        _, row = self.unanswered()
        self.came_back_failed()
        self.lapse_and_age(row)

        self.tick()
        self.tick()

        row.refresh_from_db()
        self.assertEqual((row.status, row.failure_code), ("failed", "gateway_failed"))
        self.assertEqual(self.provider.creates, 1)

    def test_a_paid_refund_beside_a_failed_one_can_be_recorded(self):
        order, row = self.unanswered()
        self.came_back_failed()
        note = self.provider.refunds[0].raw["notes"][REFUND_ATTEMPT_NOTE]
        paid = self.provider.pay(order.razorpay_payment_id, 90000, note=note)

        self.healed_then_recorded(row, "--done", paid.id)

        self.assertEqual(row.status, "processed")
        self.assertEqual(self.booked(order), (1, Decimal("900.00")))

    def test_without_a_listing_the_attempt_can_be_closed(self):
        _, row = self.unanswered()
        self.came_back_failed()
        self.provider.list_refunds_for_payment = None

        self.healed_then_recorded(row, "--no-money-moved")

        self.assertEqual((row.status, row.failure_code), ("failed", "released"))

    def test_without_a_listing_a_paid_refund_can_be_recorded(self):
        order, row = self.unanswered()
        self.provider.list_refunds_for_payment = None

        self.healed_then_recorded(row, "--done", "rfnd_P1")

        self.assertEqual(row.status, "processed")
        self.assertEqual(self.booked(order), (1, Decimal("900.00")))

    def test_a_resend_the_gateway_keeps_refusing_leaves_time_to_close_it(self):
        order, row = self.unanswered()
        self.provider.refunds.clear()

        def refused(*args):
            raise ProviderRefundRefused("insufficient balance")

        self.provider.create_refund = refused
        self.move_clock(timedelta(minutes=30))
        self.tick()  # fails the lapsed row and resends it: refused, so held
        self.move_clock(RESERVATION_TTL)
        self.tick()

        row.refresh_from_db()
        self.assertEqual(
            (row.status, row.failure_code), ("failed", "reconcile_required")
        )
        call_command(
            "reconcile_refund_attempts",
            "--refund",
            str(row.pk),
            "--no-money-moved",
            stdout=StringIO(),
        )

    def test_a_held_refund_never_sent_needs_no_listing(self):
        order = self.captured_order()
        held_auto_refund._reserve_held_intent(order.pk, order.razorpay_payment_id)
        row = Refund.objects.get(order=order)
        self.provider.list_refunds_for_payment = None
        self.lapse(row)

        self.tick()

        row.refresh_from_db()
        self.assertEqual((row.status, self.provider.creates), ("processed", 1))

    def test_an_echoed_attempt_beside_another_stays_open(self):
        """Half the order is held, so another attempt's echo leaves a balance."""
        order = self.captured_order()
        other = Refund.objects.create(
            order=order,
            amount=Decimal("450.00"),
            reason="another request",
            kind=Refund.Kind.PARTIAL,
            reserved_until=timezone.now() + timedelta(minutes=9),
        )
        self.provider.lose_response = True
        execute_held_capture_refund(order.pk, order.razorpay_payment_id)
        self.provider.lose_response = False
        row = Refund.objects.get(order=order, idempotency_key__isnull=False)
        self.came_back_failed()
        paid = self.provider.pay(
            order.razorpay_payment_id, 45000, note=f"refund-{other.pk}-order-{order.pk}"
        )
        other.delete()
        Refund.objects.create(
            order=order,
            amount=Decimal("450.00"),
            reason="dashboard",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id=paid.id,
        )
        self.lapse_and_age(row)

        self.tick()

        row.refresh_from_db()
        self.assertEqual((row.status, row.failure_code), ("failed", "gateway_failed"))
        self.assertEqual(self.provider.creates, 1)


@tag("orders")
class FailedAnswerTests(_Base):
    def test_a_create_the_gateway_answers_as_failed_is_not_booked(self):
        order = self.captured_order()
        adapter = RazorpayAdapter()
        self.provider.create_refund = adapter.create_refund
        with mock.patch.object(adapter, "_client") as client:
            client.return_value.refund.create.return_value = {
                "id": "rfnd_F",
                "status": "failed",
            }

            with self.assertRaisesMessage(RefundGatewayError, "rfnd_F"):
                self.refund(order)

        self.assertEqual(self.booked(order), (1, Decimal("0.00")))
        row = Refund.objects.get(order=order)
        self.assertEqual((row.status, row.failure_code), ("failed", "gateway_failed"))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, ALERT_RECIPIENTS=STAFF)
class EchoBeforeSweepTests(_Base):
    def echoed(self, order, **kwargs):
        row = self.lost(order, **kwargs)
        self.delivery(order, self.provider.refunds[-1])
        self.assertEqual(Refund.objects.filter(order=order).count(), 2)
        return row

    def test_the_sweep_settles_the_attempt_from_its_echo(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.echoed(order))
        drain_notifications()

        self.assertEqual((row.status, row.gateway_refund_id), ("processed", "rfnd_P1"))
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual([m for m in mail.outbox if m.to == [STAFF]], [], "it is done")
        settled = AuditEvent.objects.get(event_type="refund.settled")
        self.assertEqual(settled.detail["source_surface"], "SWEEP")
        self.assertEqual(
            self.refund(order, amount="300.00", key="next").replayed, False
        )
        self.assertEqual(self.booked(order), (2, Decimal("900.00")))

    def test_an_api_key_is_charged_for_the_echoed_money_once(self):
        order = self.captured_order()
        key, _secret = make_key(staff_user(), scopes=["refunds.create"])
        row = self.echoed(order)
        Refund.objects.filter(pk=row.pk).update(api_key=key)
        row.refresh_from_db()
        self.assertEqual(
            key_limits._spent(key, timezone.now(), None), Decimal("600.00")
        )

        self.lapsed_sweep(row)

        self.assertEqual(
            key_limits._spent(key, timezone.now(), None), Decimal("600.00")
        )

    def test_the_command_settles_the_attempt_from_its_echo(self):
        order = self.captured_order()
        row = self.echoed(order)
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapsed_sweep(row)
        self.provider.listing_error = None

        call_command("reconcile_refund_attempts", stdout=StringIO())

        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))

    def test_a_dry_run_settles_and_reports_nothing(self):
        order = self.captured_order()
        row = self.echoed(order)
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapsed_sweep(row)
        self.provider.listing_error = None
        events = AuditEvent.objects.count()

        self.sweep("--dry-run")

        self.assertEqual(self.booked(order), (2, Decimal("600.00")))
        self.assertEqual(AuditEvent.objects.count(), events)
        row.refresh_from_db()
        self.assertEqual(row.status, "failed")

    def test_a_keyed_refund_is_never_taken_as_the_notification_row(self):
        order = self.captured_order()
        row = self.lost(order, amount="300.00")
        other = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="another request",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            idempotency_key="other",
            gateway_refund_id=self.provider.refunds[0].id,
        )

        self.lapsed_sweep(row)

        self.assertTrue(Refund.objects.filter(pk=other.pk).exists())
        self.assertEqual(row.status, "failed")

    def test_only_a_notification_row_for_this_attempt_leads_to_a_listing(self):
        order = self.captured_order()
        self.reconcile_row(order, amount="300.00")
        notified = {"status": "processed", "gateway_refund_id": "rfnd_N"}
        asked = []
        self.provider.on_list = lambda: asked.append(1)
        for name, fields in {
            "another order's": {**notified, "order": self.captured_order()},
            "another amount": {**notified, "amount": Decimal("100.00")},
            "not processed": {**notified, "status": "pending"},
            "no gateway id": {"status": "processed"},
        }.items():
            with self.subTest(name):
                other = Refund.objects.create(
                    **{
                        "order": order,
                        "amount": Decimal("300.00"),
                        "reason": name,
                        "kind": Refund.Kind.PARTIAL,
                        **fields,
                    }
                )
                self.sweep()
                self.assertEqual(asked, [])
                other.delete()

    def test_the_sweep_reports_what_it_did(self):
        echoed = self.echoed(self.captured_order())
        unrelated = self.lost(self.captured_order(), key="unrelated")
        self.provider.refunds.pop()
        self.delivery(
            unrelated.order,
            self.provider.pay(unrelated.order.razorpay_payment_id, 60000, note=None),
        )
        never_sent = self.reconcile_row(self.captured_order())
        Refund.objects.filter(pk=never_sent.pk).update(
            status="pending", failure_code=None, gateway_attempted_at=None
        )
        for row in (echoed, unrelated, never_sent):
            self.lapse(row)
        out = StringIO()

        call_command("sweep_refund_reservations", stdout=out)

        self.assertIn(
            "swept 3 expired refund reservation(s) (2 reconcile_required)",
            out.getvalue(),
        )
        self.assertIn(
            f"settled refund {echoed.pk} (order {echoed.order_id})", out.getvalue()
        )
        self.assertNotIn(f"settled refund {unrelated.pk} ", out.getvalue())

    def test_only_an_unresolved_row_is_matched_to_a_notification(self):
        order = self.captured_order()
        row = self.reconcile_row(order, amount="300.00")
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="notified",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_N",
        )
        asked = []
        self.provider.on_list = lambda: asked.append(1)
        for name, fields in {
            "refused": {"failure_code": "provider_refused"},
            "released": {"reconciled_absent_at": timezone.now()},
            "bound to a gateway refund": {"gateway_refund_id": "rfnd_F"},
        }.items():
            with self.subTest(name):
                Refund.objects.filter(pk=row.pk).update(
                    failure_code="reconcile_required",
                    reconciled_absent_at=None,
                    gateway_refund_id=None,
                )
                Refund.objects.filter(pk=row.pk).update(**fields)

                self.sweep()

                self.assertEqual(asked, [])

    def test_an_unknown_outcome_is_audited(self):
        order = self.captured_order()

        row = self.lost(order)

        event = AuditEvent.objects.get(event_type="payment.refund_unknown")
        self.assertIsNotNone(event.actor)
        self.assertEqual(
            event.detail,
            {
                "refund_id": row.pk,
                "amount": "600.00",
                "currency": "INR",
                "held_until": str(row.reserved_until),
            },
        )

    def test_a_failed_attempt_leaves_another_workers_claim_alone(self):
        order = self.captured_order()
        row = self.lost(order)
        self.provider.refunds.clear()

        def taken_over(payment_id, amount_minor, idempotency_key):
            Refund.objects.filter(pk=row.pk).update(claim_token="theirs")
            raise ProviderUnavailable("response lost")

        self.provider.create_refund = taken_over

        with self.assertRaises(RefundGatewayError):
            execute_reserved_refund(self.request_by(), refund_id=row.pk)

        row.refresh_from_db()
        self.assertEqual(row.claim_token, "theirs")

    def test_an_attempt_the_listing_clears_is_counted(self):
        self.reconcile_row(self.captured_order())
        out = StringIO()

        call_command("reconcile_refund_attempts", stdout=out)

        self.assertIn("adopted 0, verified absent 1", out.getvalue())

    def test_a_row_that_changed_under_the_sweep_is_left_for_the_next(self):
        order = self.captured_order()
        row = self.echoed(order)
        with mock.patch.object(
            settlement, "settle_refund", side_effect=ExpiredRowChanged
        ):
            self.lapsed_sweep(row)

        self.assertEqual(row.status, "failed")
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))

    def test_an_unrelated_refund_is_asked_about_less_and_less(self):
        order = self.captured_order()
        row = self.lost(order)
        self.provider.refunds.clear()
        self.delivery(
            order, self.provider.pay(order.razorpay_payment_id, 60000, note=None)
        )
        asked = []
        self.provider.on_list = lambda: asked.append(1)
        self.lapsed_sweep(row)
        self.sweep()
        self.sweep()
        self.assertEqual(len(asked), 1)

        self.move_clock(timedelta(minutes=11))
        self.sweep()
        self.assertEqual(len(asked), 2)
        self.move_clock(timedelta(minutes=11))
        self.sweep()
        self.assertEqual(len(asked), 2, "the wait doubled")

        # A new notification is new evidence.
        record = self.provider.pay(
            order.razorpay_payment_id,
            60000,
            note=f"refund-{row.pk}-order-{order.pk}",
        )
        with mock.patch.object(recorded_refunds, "_swept_attempt", return_value=None):
            self.delivery(order, record)
        self.sweep()
        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("processed", record.id))

    def test_each_attempt_has_its_own_listing_wait(self):
        order = self.captured_order()
        for amount in ("300.00", "200.00"):
            self.reconcile_row(order, amount=amount)
            self.delivery(
                order,
                self.provider.pay(
                    order.razorpay_payment_id, int(Decimal(amount) * 100), note=None
                ),
            )
        asked = []
        self.provider.on_list = lambda: asked.append(1)

        self.sweep()

        self.assertEqual(len(asked), 2)

    def test_a_retry_settling_its_notification_is_audited_as_the_caller(self):
        order = self.captured_order()
        row = self.echoed(order)
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapsed_sweep(row)

        self.refund(order)

        settled = AuditEvent.objects.filter(event_type="refund.settled").latest("id")
        self.assertEqual(settled.detail["refund_id"], row.pk)
        self.assertIsNotNone(settled.actor)
        self.assertNotIn(settled.detail["source_surface"], (None, "SWEEP"))

    def test_a_provider_outage_is_retried_by_a_later_sweep(self):
        order = self.captured_order()
        row = self.echoed(order)
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapsed_sweep(row)
        self.assertEqual(row.failure_code, "reconcile_required")
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))
        self.provider.listing_error = None

        self.sweep()

        self.assertEqual(self.booked(order), (1, Decimal("600.00")))

    def test_an_echo_that_does_not_name_the_attempt_is_never_taken(self):
        for note in (None, "refund-0-order-0"):
            with self.subTest(note):
                order = self.captured_order()
                row = self.lost(order, key=f"k-{order.pk}")
                self.provider.refunds.clear()
                foreign = self.provider.pay(order.razorpay_payment_id, 60000, note=note)
                self.delivery(order, foreign)

                self.lapsed_sweep(row)
                call_command("reconcile_refund_attempts", stdout=StringIO())

                row.refresh_from_db()
                self.assertEqual(row.status, "failed")
                self.assertIsNone(row.gateway_refund_id)

    def test_a_duplicated_note_is_never_taken(self):
        order = self.captured_order()
        row = self.echoed(order, amount="300.00")
        first = self.provider.refunds[0]
        self.provider.pay(
            order.razorpay_payment_id, 30000, note=first.raw["notes"]["refund_attempt"]
        )

        self.lapsed_sweep(row)
        call_command("reconcile_refund_attempts", stdout=StringIO())

        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertEqual(self.booked(order), (2, Decimal("300.00")))

    def test_the_echoed_money_stays_booked_when_the_balance_is_spoken_for(self):
        order = self.captured_order()
        row = self.echoed(order)
        Refund.objects.create(
            order=order,
            amount=Decimal("500.00"),
            reason="refunded at the dashboard",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_DASH",
        )

        self.lapsed_sweep(row)

        self.assertEqual(row.status, "processed")
        self.assertEqual(self.booked(order), (2, Decimal("1100.00")))

    def test_a_death_inside_the_sweep_keeps_the_echo_until_the_next_one(self):
        order = self.captured_order()
        row = self.echoed(order)
        self.lapse(row)
        with mock.patch.object(settlement, "settle_refund", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.sweep()
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))

        self.sweep()

        self.assertEqual(self.booked(order), (1, Decimal("600.00")))

    def test_a_delivery_does_not_take_a_row_that_already_has_a_gateway_id(self):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))
        Refund.objects.filter(pk=row.pk).update(gateway_refund_id="rfnd_ATTACHED")

        self.delivery(order, self.provider.refunds[0])

        row.refresh_from_db()
        self.assertEqual(
            (row.status, row.gateway_refund_id), ("failed", "rfnd_ATTACHED")
        )
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, ALERT_RECIPIENTS=STAFF)
class StaffMailTests(_Base):
    def staff_mail(self):
        drain_notifications()
        return [m for m in mail.outbox if m.to == [STAFF]]

    def test_a_mail_failure_delays_the_alert_without_losing_it(self):
        row = self.lost(self.captured_order())
        with mock.patch.object(
            notifications, "send_mail", side_effect=OSError("smtp down")
        ):
            self.lapsed_sweep(row)
            self.assertEqual(self.staff_mail(), [])
        self.sweep()

        drain_notifications(now=timezone.now() + timedelta(hours=2))

        self.assertEqual(len(mail.outbox), 1)

    def test_a_queueing_failure_leaves_the_row_for_the_next_sweep(self):
        row = self.lost(self.captured_order())
        self.lapse(row)
        with mock.patch.object(notifications, "enqueue_durable", return_value=None):
            with self.assertRaises(CommandError):
                self.sweep()
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type="payment.refund_unknown_reported"
            ).count(),
            0,
        )

        self.sweep()

        self.assertEqual(len(self.staff_mail()), 1)

    def test_a_held_refund_is_mailed_only_when_it_stays_unresolved(self):
        order = self.captured_order()
        key = f"held-capture-{order.pk}-{order.razorpay_payment_id}"
        row = self.lost(order, key=key)
        self.lapsed_sweep(row)
        self.assertEqual(self.staff_mail(), [])

        Refund.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(minutes=21)
        )
        self.sweep()
        self.sweep()

        self.assertEqual(len(self.staff_mail()), 1)

    def test_a_held_refund_reopened_and_still_unknown_is_mailed(self):
        order = self.captured_order()
        key = f"held-capture-{order.pk}-{order.razorpay_payment_id}"
        row = self.lost(order, key=key)
        Refund.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(minutes=21)
        )

        self.sweep()

        self.assertEqual(len(self.staff_mail()), 1)

    def test_each_new_unknown_attempt_is_mailed_less_often(self):
        row = self.reconcile_row(self.captured_order())

        def attempt_again():
            Refund.objects.filter(pk=row.pk).update(gateway_attempted_at=timezone.now())
            self.sweep()

        self.sweep()
        attempt_again()
        self.assertEqual(len(self.staff_mail()), 1)
        self.move_clock(timedelta(minutes=61))
        self.sweep()
        self.assertEqual(len(self.staff_mail()), 2)

        self.move_clock(timedelta(minutes=61))
        attempt_again()
        self.assertEqual(len(self.staff_mail()), 2, "the wait doubled")
        self.move_clock(timedelta(minutes=61))
        self.sweep()
        self.sweep()
        self.assertEqual(len(self.staff_mail()), 3, "once for that attempt")
        self.move_clock(timedelta(days=30))
        self.sweep()
        self.assertEqual(len(self.staff_mail()), 3, "never again for that attempt")

    def test_a_held_refund_that_was_never_sent_is_not_mailed(self):
        order = self.captured_order()
        row = self.reconcile_row(order)
        Refund.objects.filter(pk=row.pk).update(
            status="pending",
            failure_code=None,
            gateway_attempted_at=None,
            idempotency_key=f"held-capture-{order.pk}-{order.razorpay_payment_id}",
            created_at=timezone.now() - timedelta(hours=1),
            reserved_until=timezone.now() + timedelta(minutes=5),
        )

        self.sweep()

        self.assertEqual(self.staff_mail(), [])

    def test_an_attempt_verified_absent_is_not_mailed(self):
        row = self.reconcile_row(self.captured_order())
        Refund.objects.filter(pk=row.pk).update(reconciled_absent_at=timezone.now())

        self.sweep()

        self.assertEqual(self.staff_mail(), [])

    def test_a_large_batch_is_one_bounded_mail(self):
        orders = [self.captured_order() for _ in range(23)]
        for order in orders:
            self.reconcile_row(order)

        self.sweep()

        [message] = self.staff_mail()
        self.assertEqual(message.subject, "Refunds with an unknown gateway outcome")
        self.assertIn("confirmed 23 refund(s)", message.body)
        self.assertEqual(message.body.count("- order "), 20)
        self.assertIn("and 3 more", message.body)


@tag("orders")
class RepeatDueTests(SimpleTestCase):
    def test_the_wait_doubles_with_each_repeat_and_stops_at_a_day(self):
        now = timezone.now()
        for repeats, hours in ((1, 1), (2, 2), (3, 4), (5, 16), (6, 24), (400, 24)):
            wait = timedelta(hours=hours)
            for ago, due in ((wait, True), (wait - timedelta(seconds=1), False)):
                earlier = [now - ago] + [now - 2 * ago] * (repeats - 1)
                with self.subTest(repeats=repeats, ago=ago):
                    self.assertIs(
                        repeat_due(earlier, now=now, first_wait=timedelta(hours=1)),
                        due,
                    )
        self.assertTrue(repeat_due([], now=now, first_wait=timedelta(hours=1)))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class UnlistableAdapterTests(_Base):
    """An adapter that cannot list refunds, and the operator's way out."""

    def stuck(self, **kwargs):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order, **kwargs))
        self.provider.list_refunds_for_payment = None
        self.later(row)
        return order, row

    def later(self, row):
        Refund.objects.filter(pk=row.pk).update(
            gateway_attempted_at=timezone.now() - timedelta(hours=1)
        )

    def command(self, *args):
        out = StringIO()
        call_command("reconcile_refund_attempts", *args, stdout=out)
        return out.getvalue()

    def by_hand(self, row, *args):
        return self.command("--refund", str(row.pk), *args)

    def test_every_row_is_reported_before_the_command_fails(self):
        _, first = self.stuck()
        _, second = self.stuck(key="second")
        out = StringIO()

        with self.assertRaisesMessage(CommandError, "failed for 2 attempt(s)"):
            call_command("reconcile_refund_attempts", stdout=out)

        for row in (first, second):
            self.assertIn(f"refund {row.pk} (", out.getvalue())

    def test_a_row_after_an_unlistable_one_is_still_resolved(self):
        order, first = self.stuck()
        other = self.captured_order()
        second = self.lost(other, key="second")
        self.lapsed_sweep(second)
        self.later(second)
        listing = Provider.list_refunds_for_payment
        payment = order.razorpay_payment_id

        def only_the_second(payment_id):
            if payment_id == payment:
                raise ProviderUnavailable("page cap")
            return listing(self.provider, payment_id)

        self.provider.list_refunds_for_payment = only_the_second
        Refund.objects.filter(pk=first.pk).update(
            gateway_attempted_at=timezone.now() - timedelta(hours=1)
        )
        Refund.objects.filter(order=other).exclude(pk=second.pk).delete()

        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("reconcile_refund_attempts", stdout=out)

        self.assertIn("adopted 1, verified absent 0", out.getvalue())
        second.refresh_from_db()
        self.assertEqual(second.status, "processed")

    def test_a_refund_seen_on_the_dashboard_is_recorded_as_done(self):
        order, row = self.stuck()

        self.by_hand(row, "--done", "rfnd_P1", "--dry-run")
        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.by_hand(row, "--done", "rfnd_P1")

        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("processed", "rfnd_P1"))
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))
        settled = AuditEvent.objects.get(event_type="refund.settled")
        self.assertEqual(settled.detail["source_surface"], "RECONCILE")

    def test_an_adapter_with_no_listing_method_at_all_can_release(self):
        _, row = self.stuck()

        class NoListing:
            pass

        with mock.patch.object(
            reconcile_command, "get_provider_adapter", return_value=NoListing()
        ):
            out = self.by_hand(row, "--no-money-moved")

        row.refresh_from_db()
        self.assertEqual((row.status, row.failure_code), ("failed", "released"))
        self.assertIsNotNone(row.gateway_attempted_at)
        self.assertIn("closed", out)
        released = AuditEvent.objects.get(
            event_type="payment.refund_reconcile_no_money_moved"
        )
        self.assertEqual(released.detail, {"refund_id": row.pk, "amount": "600.00"})

    def test_a_release_that_loses_a_race_with_a_retry_is_not_reported_done(self):
        _, row = self.stuck()
        retried_at = timezone.now() - timedelta(minutes=30)

        def retried(payment_id):
            Refund.objects.filter(pk=row.pk).update(gateway_attempted_at=retried_at)
            return []

        self.provider.list_refunds_for_payment = retried

        with self.assertRaisesMessage(CommandError, "not recorded"):
            self.by_hand(row, "--no-money-moved")

        row.refresh_from_db()
        self.assertEqual(
            (row.reconciled_absent_at, row.gateway_attempted_at), (None, retried_at)
        )

    def test_done_is_refused_unless_the_gateway_refund_fits_the_attempt(self):
        order, row = self.stuck()
        payment = order.razorpay_payment_id
        wrong = (
            "rfnd_UNKNOWN",
            self.provider.pay(payment, 10000, note=None).id,
            self.provider.pay(payment, 60000, note="refund-0-order-0").id,
            self.provider.pay(payment, 60000, note=None, status="failed").id,
        )
        for gateway_refund_id in wrong:
            with self.subTest(gateway_refund_id), self.assertRaises(CommandError):
                self.by_hand(row, "--done", gateway_refund_id)
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="another request",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            idempotency_key="other",
            gateway_refund_id="rfnd_P1",
        )
        with self.assertRaisesMessage(CommandError, "another refund"):
            self.by_hand(row, "--done", "rfnd_P1")

        row.refresh_from_db()
        self.assertEqual((row.status, row.gateway_refund_id), ("failed", None))

    def test_done_is_refused_when_the_gateway_answers_with_another_refund(self):
        order, row = self.stuck()
        self.provider.fetch_refund = lambda payment_id, refund_id: (
            self.provider.refunds[0]
        )

        with self.assertRaisesMessage(CommandError, "not a processed refund"):
            self.by_hand(row, "--done", "rfnd_OTHER")

        self.assertEqual(self.booked(order), (1, Decimal("0.00")))

    def test_done_is_refused_for_a_refund_another_row_of_that_amount_holds(self):
        order, row = self.stuck()
        holders = {
            "a keyed refund": {"status": "processed", "idempotency_key": "other"},
            "a pending one": {"status": "pending"},
            "another order's": {
                "status": "processed",
                "order": self.captured_order(),
            },
        }
        for name, fields in holders.items():
            with self.subTest(name):
                holder = Refund.objects.create(
                    **{
                        "order": order,
                        "amount": Decimal("600.00"),
                        "reason": name,
                        "kind": Refund.Kind.PARTIAL,
                        "gateway_refund_id": "rfnd_P1",
                        **fields,
                    }
                )
                with self.assertRaisesMessage(CommandError, "another refund"):
                    self.by_hand(row, "--done", "rfnd_P1")
                holder.delete()

    def test_a_released_attempt_is_closed_and_only_a_new_key_sends(self):
        order, row = self.stuck()
        self.provider.refunds.clear()

        self.by_hand(row, "--no-money-moved", "--dry-run")
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")
        self.by_hand(row, "--no-money-moved")

        with self.assertRaisesMessage(RefundRefused, "was closed") as caught:
            self.refund(order)
        self.assertEqual(caught.exception.cause, ErrorCode.REFUND_ATTEMPT_CLOSED)
        self.assertEqual(self.provider.creates, 1)
        self.refund(order, key="new")
        self.assertEqual(self.provider.creates, 2)
        self.assertEqual(self.booked(order), (2, Decimal("600.00")))

    def test_the_held_worker_does_not_resend_a_released_attempt(self):
        order = self.captured_order()
        self.provider.lose_response = True
        execute_held_capture_refund(order.pk, order.razorpay_payment_id)
        self.provider.lose_response = False
        row = self.lapsed_sweep(Refund.objects.get(order=order))
        self.provider.list_refunds_for_payment = None
        self.later(row)
        self.by_hand(row, "--no-money-moved")

        with self.assertNoLogs("orders.held_auto_refund", "CRITICAL"):
            with mock.patch.object(held_auto_refund, "_enqueue") as enqueue:
                held_auto_refund.reconcile_held_capture_refunds()
            execute_held_capture_refund(order.pk, order.razorpay_payment_id)

        enqueue.assert_not_called()
        self.assertEqual(self.provider.creates, 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.failure_code), ("failed", "released"))

    def test_an_attempt_still_in_flight_cannot_be_released(self):
        _, row = self.stuck()
        Refund.objects.filter(pk=row.pk).update(gateway_attempted_at=timezone.now())

        with self.assertRaises(CommandError):
            self.by_hand(row, "--no-money-moved")

        row.refresh_from_db()
        self.assertIsNone(row.reconciled_absent_at)

    def test_a_resolved_or_unknown_row_cannot_be_recorded_by_hand(self):
        order, row = self.stuck()
        refused = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="refused by the gateway",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )
        done = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="done",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_DONE",
        )
        for pk in (refused.pk, done.pk, row.pk + 1000):
            with self.subTest(pk), self.assertRaisesMessage(CommandError, "not an"):
                self.command("--refund", str(pk), "--no-money-moved")
        self.by_hand(row, "--no-money-moved")
        with self.assertRaisesMessage(CommandError, "not an"):
            self.by_hand(row, "--no-money-moved")

    def test_only_an_unresolved_attempt_can_be_recorded_by_hand(self):
        row = self.lost(self.captured_order())
        for args in (
            ["--refund", str(row.pk), "--no-money-moved"],
            ["--refund", str(row.pk)],
            ["--no-money-moved"],
        ):
            with self.subTest(args), self.assertRaises(CommandError):
                self.command(*args)
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class FailedAtGatewayTests(_Base):
    def failed(self, status="failed"):
        order = self.captured_order()
        row = self.lapsed_sweep(self.lost(order))
        Refund.objects.filter(pk=row.pk).update(
            gateway_attempted_at=timezone.now() - timedelta(hours=1)
        )
        self.provider.refunds[0] = RefundRecord(
            **{**vars(self.provider.refunds[0]), "status": status}
        )
        return order, row

    def release(self, row):
        call_command(
            "reconcile_refund_attempts",
            "--refund",
            str(row.pk),
            "--no-money-moved",
            stdout=StringIO(),
        )

    def test_a_released_failed_refund_allows_a_new_one_and_is_not_resent(self):
        order, row = self.failed()

        self.release(row)
        with self.assertRaisesMessage(RefundRefused, "was closed"):
            self.refund(order)
        self.assertEqual(self.provider.creates, 1)
        self.refund(order, key="new")

        self.assertEqual(self.provider.creates, 2)
        self.assertEqual(Refund.refunded_total(order), Decimal("600.00"))

    def test_a_refund_the_gateway_has_not_failed_is_not_released(self):
        for status in ("processed", "pending"):
            with self.subTest(status):
                self.provider.refunds.clear()
                order = self.captured_order()
                row = self.lapsed_sweep(self.lost(order, key=status))
                Refund.objects.filter(pk=row.pk).update(
                    gateway_attempted_at=timezone.now() - timedelta(hours=1)
                )
                self.provider.refunds[0] = RefundRecord(
                    **{**vars(self.provider.refunds[0]), "status": status}
                )
                with self.assertRaisesMessage(CommandError, status):
                    self.release(row)
                row.refresh_from_db()
                self.assertIsNone(row.reconciled_absent_at)

    def holding_an_id(self):
        """The gateway answered with an id, and the store could not settle it."""
        order = self.captured_order()
        with mock.patch.object(
            settlement, "settle_refund", side_effect=OperationalError("db down")
        ):
            with self.assertRaises(OperationalError):
                self.refund(order)
        # The state older releases swept such a row into.
        row = Refund.objects.get(order=order)
        Refund.objects.filter(pk=row.pk).update(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
            reserved_until=None,
            gateway_attempted_at=timezone.now() - timedelta(hours=1),
        )
        row.refresh_from_db()
        self.assertEqual(row.gateway_refund_id, "rfnd_P1")
        self.provider.list_refunds_for_payment = None
        return order, row

    def test_a_row_holding_a_refund_id_is_released_only_if_that_refund_failed(self):
        _, row = self.holding_an_id()
        record = self.provider.refunds[0]

        def answer(**change):
            found = RefundRecord(**{**vars(record), **change})
            self.provider.fetch_refund = lambda payment_id, refund_id: found

        def unreachable(payment_id, refund_id):
            raise ProviderUnavailable("down")

        for name, arrange, message in (
            ("paid", lambda: answer(), "'processed', not failed"),
            ("pending", lambda: answer(status="pending"), "'pending', not failed"),
            (
                "another refund",
                lambda: answer(id="rfnd_X", status="failed"),
                "not failed",
            ),
            (
                "unreachable",
                lambda: setattr(self.provider, "fetch_refund", unreachable),
                "did not return rfnd_P1",
            ),
        ):
            with self.subTest(name):
                arrange()
                with self.assertRaisesMessage(CommandError, message):
                    self.release(row)
                row.refresh_from_db()
                self.assertEqual(row.failure_code, "reconcile_required")

        answer(status="failed")
        self.release(row)
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "released")

    def test_a_refund_id_attached_during_the_release_stops_it(self):
        _, row = self.failed()
        self.provider.on_list = lambda: Refund.objects.filter(pk=row.pk).update(
            gateway_refund_id="rfnd_ATTACHED"
        )

        with self.assertRaisesMessage(CommandError, "not recorded"):
            self.release(row)

        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reconcile_required")

    def test_an_unreadable_listing_releases_nothing(self):
        _, row = self.failed()
        self.provider.listing_error = ProviderUnavailable("down")

        with self.assertRaises(CommandError):
            self.release(row)

        row.refresh_from_db()
        self.assertIsNone(row.reconciled_absent_at)


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class LateRetryRaceTests(_LateRetry, TransactionTestCase):
    request_by = RefundInFlightBase.request_by
    captured_order = RefundInFlightBase.captured_order
    reconcile_row = RefundInFlightBase.reconcile_row
    lapse = RefundInFlightBase.lapse
    deliver = WebhookTestCase.deliver
    sign = WebhookTestCase.sign

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs real connections and PostgreSQL row locks")
        RefundInFlightBase.setUp(self)
        self.install()

    def test_retry_webhook_and_sweeps_book_the_money_once(self):
        order = self.captured_order()
        row = self.lost(order)
        self.lapse(row)
        self.sweep()
        record = self.provider.refunds[0]
        start = threading.Barrier(4)
        errors = []

        def run(target):
            try:
                start.wait(timeout=15)
                target()
            except (RefundRefused, RefundGatewayError):
                pass  # a loser of the race is told to retry
            except Exception as exc:  # noqa: BLE001 -- asserted below
                errors.append(exc)
            finally:
                connection.close()

        threads = [
            threading.Thread(target=run, args=(target,), daemon=True)
            for target in (
                lambda: self.refund(order),
                lambda: self.delivery(order, record),
                self.sweep,
                self.sweep,
            )
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.sweep()
        self.assertEqual(self.provider.creates, 1)
        self.assertEqual(Refund.refunded_total(order), Decimal("600.00"))
        self.assertEqual(
            Refund.objects.filter(order=order, status="processed").count(), 1
        )

    def test_an_echo_is_settled_once_by_overlapping_sweeps_and_a_retry(self):
        order = self.captured_order()
        row = self.lost(order)
        self.delivery(order, self.provider.refunds[0])
        self.provider.listing_error = ProviderUnavailable("down")
        self.lapse(row)
        self.sweep()
        self.provider.listing_error = None
        both_listing = threading.Barrier(2)
        self.provider.on_list = lambda: both_listing.wait(timeout=15)
        errors = []

        def run():
            try:
                self.sweep()
            except Exception as exc:  # noqa: BLE001 -- asserted below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertEqual(self.booked(order), (1, Decimal("600.00")))
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")

    def test_a_refusal_answered_while_a_second_executor_sends_keeps_the_hold(self):
        order = self.captured_order()
        sent_again = threading.Event()
        in_create = threading.Event()
        create = self.provider.create_refund
        raised = []

        def refuse_late(*args):
            self.provider.create_refund = create
            in_create.set()
            sent_again.wait(timeout=15)
            raise ProviderRefundRefused("insufficient balance")

        self.provider.create_refund = refuse_late

        def first():
            try:
                self.refund(order)
            except Exception as exc:  # noqa: BLE001 -- asserted below
                raised.append(type(exc))
            finally:
                connection.close()

        thread = threading.Thread(target=first, daemon=True)
        thread.start()
        self.assertTrue(in_create.wait(timeout=15))
        row = Refund.objects.get(order=order)
        self.provider.lose_response = True
        with self.assertRaises(RefundGatewayError):
            execute_reserved_refund(self.request_by(), refund_id=row.pk)
        sent_again.set()
        thread.join(timeout=60)

        row.refresh_from_db()
        self.assertEqual(raised, [RefundGatewayError])
        self.assertEqual(row.status, "pending")

    def test_two_operators_cannot_record_one_refund_on_two_attempts(self):
        order = self.captured_order()
        rows = [self.reconcile_row(order), self.reconcile_row(order)]
        for row in rows:
            Refund.objects.filter(pk=row.pk).update(idempotency_key=f"k-{row.pk}")
        self.provider.pay(order.razorpay_payment_id, 30000, note=None)
        both_checked = threading.Barrier(2)
        fetch = self.provider.fetch_refund

        def together(payment_id, refund_id):
            both_checked.wait(timeout=15)
            return fetch(payment_id, refund_id)

        self.provider.fetch_refund = together
        refused = []

        def done(row):
            try:
                call_command(
                    "reconcile_refund_attempts",
                    "--refund",
                    str(row.pk),
                    "--done",
                    "rfnd_P1",
                    stdout=StringIO(),
                )
            except Exception as exc:  # noqa: BLE001 -- asserted below
                refused.append(type(exc))
            finally:
                connection.close()

        threads = [
            threading.Thread(target=done, args=(row,), daemon=True) for row in rows
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(refused, [CommandError])
        self.assertEqual(self.booked(order), (2, Decimal("300.00")))
        self.assertEqual(
            sorted(Refund.objects.values_list("status", flat=True)),
            ["failed", "processed"],
        )
