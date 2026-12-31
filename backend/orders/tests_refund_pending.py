"""A refund counts as paid only once the gateway says ``processed``."""

from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import override_settings, tag
from django.utils import timezone
from razorpay.errors import BadRequestError, ServerError

from common.error_codes import ErrorCode
from common.models import AuditEvent
from common.notifications import drain_notifications
from orders.held_auto_refund import reconcile_held_capture_refunds
from orders.management.commands import sweep_refund_reservations as sweep_command
from orders.models import (
    OrderItem,
    Refund,
    RefundRequest,
    ReturnRequest,
)
from orders.provider import REFUND_ATTEMPT_NOTE, RazorpayAdapter
from orders.refunds import (
    RefundGatewayError,
    RefundGatewayFailed,
    RefundRefused,
    gateway_refund_key,
    issue_refund,
    outcome,
)
from orders.returns import ReturnTransitionRefused, transition_return
from orders.tests_refund_reconcile import RefundInFlightBase
from orders.tests_webhooks import WEBHOOK_SECRET, WebhookTestCase
from orders.webhooks import _reconcile_recorded_refunds
from products.models import Product, StockMovement
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import create_booking_intent, is_booking_intent
from shipping.models import ShippingProvider
from shipping.tasks import book_shipment_task

STAFF = "finance@example.com"
GATEWAY_ID = "rfnd_SLOW1"


class _BareIdAdapter(RazorpayAdapter):
    """A custom adapter written before the status mattered."""

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        return GATEWAY_ID


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, ALERT_RECIPIENTS=STAFF)
class PendingRefundBase(RefundInFlightBase, WebhookTestCase):
    def setUp(self):
        super().setUp()
        self.gateway = self.razorpay_mock()
        self.order = self.captured_order()
        self.answers("pending")

    def entity(self, status, *, gateway_id=GATEWAY_ID, amount=60000, note=None):
        entity = {
            "id": gateway_id,
            "payment_id": self.order.razorpay_payment_id,
            "amount": amount,
            "currency": "INR",
            "notes": {REFUND_ATTEMPT_NOTE: note} if note else [],
        }
        if status is not None:
            entity["status"] = status
        return entity

    def answers(self, status, **kwargs):
        """What create, fetch and the listing say from now on."""
        record = self.entity(status, **kwargs)
        self.gateway.refund.create.return_value = record
        self.gateway.refund.fetch.return_value = record

    def refund(self, amount="600.00", key="slow-1"):
        return issue_refund(
            self.request_by(),
            order_id=self.order.pk,
            amount=Decimal(amount),
            reason="damaged",
            idempotency_key=key,
            source="test",
        ).refund

    def webhook(self, event, status, **kwargs):
        entity = self.entity(status, **kwargs)
        response = self.deliver(
            {"event": event, "payload": {"refund": {"entity": entity}}},
            event_id=f"evt_{event}_{entity['id']}_{status}",
        )
        self.assertEqual(response.status_code, 200)

    def sweep(self):
        call_command("sweep_refund_reservations", stdout=StringIO())

    def lapse(self, refund):
        Refund.objects.filter(pk=refund.pk).update(
            reserved_until=timezone.now() - timezone.timedelta(hours=1),
            created_at=timezone.now() - timezone.timedelta(hours=1),
        )

    def mails(self, subject):
        drain_notifications()
        from django.core import mail

        return [m for m in mail.outbox if subject in m.subject]

    def assert_not_booked(self, refund, *, left="300.00"):
        refund.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(refund.status, "pending")
        self.assertEqual(refund.gateway_refund_id, GATEWAY_ID)
        self.assertEqual(self.order.payment_status, "captured")
        self.assertIsNone(self.order.refunded_at)
        self.assertEqual(Refund.refunded_total(self.order), Decimal("0.00"))
        self.assertEqual(self.order.refundable_remaining, Decimal(left))
        self.assertEqual(self.mails("refund has been settled"), [])

    def assert_booked_once(self, refund):
        refund.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(refund.status, "processed")
        self.assertEqual(Refund.objects.filter(order=self.order).count(), 1)
        self.assertEqual(self.order.payment_status, "partially_refunded")
        self.assertEqual(self.order.refundable_remaining, Decimal("300.00"))
        self.assertEqual(len(self.mails("refund has been settled")), 1)

    def assert_failed_and_freed(self, refund):
        refund.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(
            (refund.status, refund.failure_code), ("failed", "gateway_failed")
        )
        self.assertEqual(self.order.payment_status, "captured")
        self.assertEqual(self.order.refundable_remaining, Decimal("900.00"))
        self.assertEqual(len(self.mails("failed at the gateway")), 1)


class CreateAnswerTests(PendingRefundBase):
    def test_a_pending_answer_reserves_and_books_nothing(self):
        self.assert_not_booked(self.refund())

    def test_an_unknown_or_missing_status_is_undecided(self):
        for number, status in enumerate(("queued", None, "PROCESSED"), 1):
            with self.subTest(status=status):
                self.order = self.captured_order()
                self.answers(status, gateway_id=f"rfnd_ODD{number}")

                refund = self.refund(key=f"odd-{number}")

                self.assertEqual(refund.status, "pending")
                self.assertEqual(refund.gateway_refund_id, f"rfnd_ODD{number}")

    @override_settings(
        PAYMENT_PROVIDER_ADAPTER="orders.tests_refund_pending._BareIdAdapter"
    )
    def test_an_adapter_that_returns_only_an_id_settles_through_the_lookup(self):
        refund = self.refund()
        self.assert_not_booked(refund)

        self.answers("processed")
        self.sweep()

        self.assert_booked_once(refund)

    def test_a_failed_answer_frees_the_amount_and_the_key_is_closed(self):
        self.answers("failed")

        with self.assertRaises(RefundGatewayFailed):
            self.refund()

        self.assert_failed_and_freed(Refund.objects.get(order=self.order))
        with self.assertRaisesMessage(RefundRefused, "new Idempotency-Key") as caught:
            self.refund()
        self.assertEqual(caught.exception.cause, ErrorCode.REFUND_ATTEMPT_CLOSED)
        self.assertEqual(self.gateway.refund.create.call_count, 1)

    def test_a_pending_refund_cannot_be_paid_twice_or_sent_again(self):
        refund = self.refund()

        with self.assertRaises(RefundRefused):
            self.refund(amount="600.00", key="other")
        self.lapse(refund)
        self.assertEqual(self.refund().status, "pending")

        self.assertEqual(self.gateway.refund.create.call_count, 1)
        self.assert_not_booked(refund)

    def test_the_rest_of_the_order_can_still_be_refunded(self):
        self.refund()
        self.lapse(Refund.objects.get(order=self.order))
        self.answers("processed", gateway_id="rfnd_REST", amount=30000)

        rest = self.refund(amount="300.00", key="rest")

        self.assertEqual(rest.status, "processed")
        self.order.refresh_from_db()
        self.assertEqual(self.order.refundable_remaining, Decimal("0.00"))


class SettlingTests(PendingRefundBase):
    def test_the_sweep_books_it_once_the_gateway_has_processed_it(self):
        refund = self.refund()
        self.lapse(refund)
        self.sweep()
        self.assert_not_booked(refund)

        self.answers("processed")
        self.sweep()
        self.sweep()

        self.assert_booked_once(refund)

    def test_pending_then_failed_at_the_sweep_frees_the_amount_once(self):
        refund = self.refund()
        self.answers("failed")

        self.sweep()
        self.sweep()
        self.webhook("refund.failed", "failed")

        self.assert_failed_and_freed(refund)

    def test_the_processed_webhook_books_it(self):
        refund = self.refund()

        self.webhook("refund.processed", "processed")
        self.sweep()

        self.assert_booked_once(refund)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.REFUND_SETTLED
            ).count(),
            1,
        )

    def test_the_failed_webhook_releases_it(self):
        refund = self.refund()

        self.webhook("refund.failed", "failed")

        self.assert_failed_and_freed(refund)

    def test_a_booking_event_that_says_pending_books_nothing(self):
        refund = self.refund()

        self.webhook("refund.processed", "pending")

        self.assert_not_booked(refund)

    def test_a_failure_after_booking_is_reported_not_unwound(self):
        self.answers("processed")
        refund = self.refund()

        self.webhook("refund.failed", "failed")

        self.assert_booked_once(refund)
        self.assertEqual(len(self.mails("failed at the gateway")), 1)

    def test_an_unreadable_status_is_reported_to_staff(self):
        refund = self.refund()
        self.lapse(refund)
        self.sweep()
        self.assertEqual(self.mails("not confirmed"), [])

        self.answers(None)
        self.sweep()
        self.sweep()

        self.assertEqual(len(self.mails("not confirmed")), 1)
        self.assert_not_booked(refund)

    def test_one_refund_the_gateway_cannot_show_does_not_stop_the_others(self):
        first = self.refund()
        self.answers("pending", gateway_id="rfnd_SECOND", amount=30000)
        second = self.refund(amount="300.00", key="second")
        self.gateway.refund.fetch.side_effect = [
            OSError("down"),
            self.entity("failed", gateway_id="rfnd_SECOND", amount=30000),
        ]

        self.sweep()

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("pending", "failed"))


class AwaitingGuardTests(PendingRefundBase):
    """What may never happen to a refund the gateway holds."""

    def held_refund(self):
        refund = self.refund(
            key=f"held-capture-{self.order.pk}-{self.order.razorpay_payment_id}"
        )
        self.lapse(refund)
        return refund

    def test_a_lapsed_hold_is_not_swept_or_counted_as_lapsed(self):
        self.lapse(self.refund())
        output = StringIO()

        call_command("sweep_refund_reservations", "--dry-run", stdout=output)

        self.assertIn("0 would be swept", output.getvalue())

    def test_an_id_stored_after_the_sweep_picked_the_row_stops_the_lapse(self):
        refund = self.refund()
        Refund.objects.filter(pk=refund.pk).update(gateway_refund_id=None)
        self.lapse(refund)
        lapse_one = sweep_command.Command._settle_lapsed

        def answered_first(command, candidate, **kwargs):
            Refund.objects.filter(pk=refund.pk).update(gateway_refund_id=GATEWAY_ID)
            return lapse_one(command, candidate, **kwargs)

        with mock.patch.object(sweep_command.Command, "_settle_lapsed", answered_first):
            self.sweep()

        self.assert_not_booked(refund)

    def test_the_held_capture_reconciler_leaves_it_pending(self):
        refund = self.held_refund()

        reconcile_held_capture_refunds()

        self.assert_not_booked(refund)

    def test_a_held_refund_on_its_way_is_not_reported_as_unknown(self):
        refund = self.held_refund()

        self.sweep()

        self.assert_not_booked(refund)
        self.assertEqual(self.mails("unknown gateway outcome"), [])

    def test_a_processed_lookup_for_other_money_books_nothing(self):
        refund = self.refund()
        for change in ({"amount": 100}, {"gateway_id": "rfnd_OTHER"}):
            with self.subTest(change):
                self.answers("processed", **change)

                self.sweep()

                self.assert_not_booked(refund)

    def test_a_repeated_failed_delivery_records_one_failure(self):
        refund = self.refund()

        self.webhook("refund.failed", "failed")
        self.webhook("refund.failed", "failed", note="second-delivery")

        self.assert_failed_and_freed(refund)
        self.assertEqual(
            AuditEvent.objects.filter(event_type="payment.refund_failed").count(), 1
        )


class SettlersRaceTests(PendingRefundBase):
    def test_a_lookup_answered_after_the_webhook_books_nothing_twice(self):
        refund = self.refund()

        def fetch(*args, **kwargs):
            self.webhook("refund.processed", "processed")
            return self.entity("processed")

        self.gateway.refund.fetch.side_effect = fetch
        self.sweep()

        self.assert_booked_once(refund)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.REFUND_SETTLED
            ).count(),
            1,
        )


class AnswerRacesTests(PendingRefundBase):
    """The webhook lands before this store has stored the create answer."""

    def webhook_during_create(self, event, status):
        def create(payload, **kwargs):
            note = payload["notes"][REFUND_ATTEMPT_NOTE]
            self.webhook(event, status, note=note)
            return self.entity("pending", note=note)

        self.gateway.refund.create.side_effect = create

    def test_processed_before_the_pending_answer(self):
        self.webhook_during_create("refund.processed", "processed")

        refund = self.refund()

        self.assertEqual(refund.status, "processed")
        self.assert_booked_once(refund)

    def test_failed_before_the_pending_answer(self):
        self.webhook_during_create("refund.failed", "failed")

        with self.assertRaises(RefundGatewayFailed):
            self.refund()

        self.assert_failed_and_freed(Refund.objects.get(order=self.order))


class LostAnswerTests(PendingRefundBase):
    """The create answer, or the write that stores it, never happened."""

    def crashed(self):
        with mock.patch.object(
            outcome, "_hold", side_effect=RuntimeError("process died")
        ):
            with self.assertRaises(RuntimeError):
                self.refund()
        refund = Refund.objects.get(order=self.order)
        self.assertEqual((refund.status, refund.gateway_refund_id), ("pending", None))
        return refund

    def listed(self, status, refund):
        self.gateway.payment.fetch_multiple_refund.return_value = {
            "items": [self.entity(status, note=gateway_refund_key(refund))]
        }
        self.answers(status, note=gateway_refund_key(refund))

    def test_a_retry_adopts_the_listed_pending_refund_without_sending(self):
        refund = self.crashed()
        self.listed("pending", refund)
        self.lapse(refund)
        self.sweep()

        self.assertEqual(self.refund().status, "pending")

        self.assertEqual(self.gateway.refund.create.call_count, 1)
        self.assert_not_booked(refund)

    def test_a_listed_refund_another_attempt_holds_is_not_taken(self):
        refund = self.crashed()
        Refund.objects.create(
            order=self.order,
            amount=Decimal("100.00"),
            reason="another attempt",
            idempotency_key="other",
            status=Refund.Status.PROCESSED,
            gateway_refund_id=GATEWAY_ID,
        )
        self.listed("pending", refund)
        self.lapse(refund)
        self.sweep()

        with self.assertRaises(RefundGatewayError):
            self.refund()

        self.assertEqual(self.gateway.refund.create.call_count, 1)

    def test_a_retry_releases_a_listed_failed_refund(self):
        refund = self.crashed()
        self.listed("failed", refund)
        self.lapse(refund)
        self.sweep()

        with self.assertRaises(RefundGatewayFailed):
            self.refund()

        self.assertEqual(self.gateway.refund.create.call_count, 1)
        self.assert_failed_and_freed(refund)

    def test_the_command_holds_a_listed_pending_refund(self):
        refund = self.crashed()
        self.listed("pending", refund)
        self.lapse(refund)
        self.sweep()

        call_command("reconcile_refund_attempts", stdout=StringIO())

        self.assert_not_booked(refund)
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_refund_attempts",
                refund=refund.pk,
                done=GATEWAY_ID,
                stdout=StringIO(),
            )

    def test_the_webhooks_settle_a_swept_attempt_by_its_note(self):
        for event, check in (
            ("refund.processed", self.assert_booked_once),
            ("refund.failed", self.assert_failed_and_freed),
        ):
            with self.subTest(event=event):
                from django.core import mail

                self.order = self.captured_order()
                self.answers("pending", gateway_id=f"rfnd_{event[-6:]}")
                gateway_id = f"rfnd_{event[-6:]}"
                with mock.patch.object(
                    outcome, "_hold", side_effect=RuntimeError("died")
                ):
                    with self.assertRaises(RuntimeError):
                        self.refund(key=event)
                refund = Refund.objects.get(order=self.order)
                self.lapse(refund)
                self.sweep()
                drain_notifications()
                mail.outbox.clear()

                self.webhook(
                    event,
                    event.split(".")[1],
                    gateway_id=gateway_id,
                    note=gateway_refund_key(refund),
                )

                check(refund)

    def test_a_crash_while_releasing_leaves_it_for_the_next_sweep(self):
        refund = self.refund()
        self.answers("failed")

        with mock.patch.object(
            outcome,
            "queue_refund_failed",
            side_effect=RuntimeError("process died"),
        ):
            self.sweep()
        self.assert_not_booked(refund)
        self.sweep()

        self.assert_failed_and_freed(refund)


class StaffAndCustomerSurfaceTests(PendingRefundBase):
    def post_refund(self, key="api-1"):
        self.client.force_authenticate(self.make_staff())
        return self.client.post(
            f"/api/v1/admin/orders/{self.order.pk}/refund/",
            {"amount": "600.00", "reason": "damaged"},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_the_api_answers_on_its_way(self):
        response = self.post_refund()

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["message"], "Refund on its way")
        self.assertEqual(response.data["refund"]["status"], "pending")
        self.assertEqual(response.data["payment_status"], "captured")

    def test_the_api_says_a_failed_refund_paid_nothing(self):
        self.answers("failed")

        first = self.post_refund()
        retried = self.client.post(
            f"/api/v1/admin/orders/{self.order.pk}/refund/",
            {"amount": "600.00", "reason": "damaged"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="api-1",
        )

        for response in (first, retried):
            self.assertEqual(response.status_code, 409, response.data)
            self.assertIn("no money moved", response.data["error"])
            self.assertEqual(response.data["code"], "refund_attempt_closed")

    def test_a_return_is_approved_and_linked_while_the_money_is_on_its_way(self):
        returned = ReturnRequest.objects.create(order=self.order, reason_code="damaged")
        self.staff.is_superuser = True
        self.answers("pending", amount=90000)

        moved = transition_return(
            self.request_by(), returned, from_status="requested", to_status="approved"
        )

        self.assertEqual(moved.status, "approved")
        self.assertEqual(moved.refund.status, "pending")
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, "captured")

    def test_an_admin_approves_a_refund_request_while_it_is_on_its_way(self):
        asked = RefundRequest.objects.create(
            order=self.order, requester=self.staff, reason="damaged"
        )
        self.answers("pending", amount=90000)
        boss = self.make_user(username="boss")
        boss.is_staff = boss.is_superuser = True
        boss.save()
        self.client.force_login(boss)
        data = {
            "action": "approve_requests",
            "_selected_action": [str(asked.pk)],
            "select_across": "0",
            "confirm": "yes",
            "confirmation_note": "ok",
        }

        response = self.client.post("/admin/orders/refundrequest/", data, follow=True)

        asked.refresh_from_db()
        self.assertEqual(asked.status, "approved")
        self.assertContains(response, "on its way")
        self.assertEqual(Refund.refunded_total(self.order), Decimal("0.00"))

    def test_a_resend_the_gateway_cannot_answer_keeps_the_money_reserved(self):
        refund = self.refund()
        self.gateway.refund.fetch.side_effect = OSError("down")

        with self.assertRaises(RefundGatewayError):
            self.refund()

        self.lapse(refund)
        self.assert_not_booked(refund)


@override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
class FullRefundHoldsTheGoodsTests(PendingRefundBase):
    """Nothing ships while the whole amount is on its way back."""

    def setUp(self):
        super().setUp()
        self.product = Product.objects.create(name="Attar", price=Decimal("900.00"))
        self.sell()
        self.clerk = self.make_staff()

    def sell(self):
        """One line and the sale movement that lets ``self.order`` ship."""
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            quantity=1,
            price=Decimal("900.00"),
        )
        StockMovement.objects.create(
            order=self.order,
            product=self.product,
            delta=-1,
            stock_after=0,
            reason=StockMovement.Reason.SALE,
        )

    def full_refund(self):
        self.answers("pending", amount=90000)
        return self.refund(amount="900.00", key="all")

    def fulfil(self):
        self.client.force_authenticate(self.clerk)
        return self.client.post(f"/api/v1/admin/orders/{self.order.pk}/fulfill/")

    def test_the_api_refuses_to_ship_until_the_gateway_fails_the_refund(self):
        self.full_refund()

        response = self.fulfil()

        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn("nothing may ship", str(response.data))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")

        self.webhook("refund.failed", "failed", amount=90000)

        self.assertEqual(self.fulfil().status_code, 200)

    def test_a_save_that_ships_is_refused(self):
        self.full_refund()
        self.order.status = "shipped"

        with self.assertRaisesMessage(ValueError, "nothing may ship"):
            self.order.save(update_fields=["status"])

    def test_processed_and_held_refunds_are_added_up(self):
        self.answers("processed", gateway_id="rfnd_PART", amount=30000)
        self.refund(amount="300.00", key="part")
        self.assertEqual(self.fulfil().status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "shipped")
        self.order = self.captured_order()
        self.sell()
        self.answers("processed", gateway_id="rfnd_PART2", amount=30000)
        self.refund(amount="300.00", key="part-2")
        self.answers("pending", gateway_id="rfnd_REST", amount=60000)
        self.refund(key="rest")

        response = self.fulfil()

        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn("nothing may ship", str(response.data))

    def test_no_carrier_pickup_is_booked_until_the_refund_fails(self):
        provider = ShippingProvider.objects.create(code="fake", name="Fake")
        shipment, _ = create_booking_intent(self.order, FakeShippingAdapter(), provider)
        self.full_refund()

        with self.assertLogs("shipping.tasks", level="WARNING"):
            book_shipment_task.run(shipment.pk)

        shipment.refresh_from_db()
        self.assertTrue(is_booking_intent(shipment))

        self.webhook("refund.failed", "failed", amount=90000)
        book_shipment_task.run(shipment.pk)

        shipment.refresh_from_db()
        self.assertFalse(is_booking_intent(shipment))


class BookedThenFailedTests(PendingRefundBase):
    """The webhook booked a lost answer's refund, then the gateway failed it."""

    def sweep_without_listing(self):
        listing = self.gateway.payment.fetch_multiple_refund
        listing.side_effect = OSError("down")
        self.sweep()
        listing.side_effect = None

    def assert_still_booked(self):
        self.order.refresh_from_db()
        self.assertEqual(Refund.refunded_total(self.order), Decimal("600.00"))
        self.assertEqual(self.order.payment_status, "partially_refunded")

    def test_a_same_key_retry_keeps_the_booked_row_and_refuses(self):
        for status in ("failed", "pending"):
            with self.subTest(status):
                self.order = self.captured_order()
                self.answers("pending", gateway_id=f"rfnd_{status}")
                self.gateway.refund.create.reset_mock()
                self.booked_echo_for(status)

    def booked_echo_for(self, status):
        gateway_id = f"rfnd_{status}"
        with mock.patch.object(outcome, "_hold", side_effect=RuntimeError("died")):
            with self.assertRaises(RuntimeError):
                self.refund(key=status)
        attempt = Refund.objects.get(order=self.order)
        self.webhook("refund.processed", "processed", gateway_id=gateway_id)
        self.lapse(attempt)
        self.sweep_without_listing()
        self.answers(status, gateway_id=gateway_id, note=gateway_refund_key(attempt))

        with self.assertRaises(RefundGatewayError):
            self.refund(key=status)

        self.assert_still_booked()
        self.assertEqual(self.gateway.refund.create.call_count, 1)

    def test_the_command_keeps_the_booked_row_too(self):
        with mock.patch.object(outcome, "_hold", side_effect=RuntimeError("died")):
            with self.assertRaises(RuntimeError):
                self.refund()
        attempt = Refund.objects.get(order=self.order)
        self.webhook("refund.processed", "processed")
        self.lapse(attempt)
        self.sweep_without_listing()
        failed = self.entity("failed", note=gateway_refund_key(attempt))
        self.gateway.payment.fetch_multiple_refund.return_value = {"items": [failed]}
        output = StringIO()

        call_command("reconcile_refund_attempts", stdout=output)

        self.assertIn("already booked", output.getvalue())
        self.assert_still_booked()


class UnknownRefundIdTests(PendingRefundBase):
    """``--no-money-moved`` for a held id the gateway says it does not know."""

    def setUp(self):
        super().setUp()
        self.held = self.refund()
        self.lapse(self.held)
        Refund.objects.filter(pk=self.held.pk).update(
            gateway_attempted_at=timezone.now() - timezone.timedelta(hours=1)
        )
        self.gateway.payment.fetch_multiple_refund.return_value = {"items": []}
        self.gateway.refund.fetch.side_effect = BadRequestError(
            "The id provided does not exist"
        )

    def close(self):
        call_command(
            "reconcile_refund_attempts",
            refund=self.held.pk,
            no_money_moved=True,
            stdout=StringIO(),
        )

    def assert_still_held(self):
        self.held.refresh_from_db()
        self.assertEqual(
            (self.held.status, self.held.gateway_refund_id), ("pending", GATEWAY_ID)
        )

    def test_it_closes_the_attempt_for_good_and_frees_the_amount(self):
        self.close()

        self.held.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(
            (self.held.status, self.held.failure_code), ("failed", "released")
        )
        self.assertEqual(self.order.refundable_remaining, Decimal("900.00"))
        with self.assertRaisesMessage(RefundRefused, "never sent again"):
            self.refund()
        self.assertEqual(self.gateway.refund.create.call_count, 1)

    def test_an_error_or_a_timeout_refuses(self):
        for error in (OSError("down"), TimeoutError(), ServerError("500")):
            with self.subTest(error=type(error).__name__):
                self.gateway.refund.fetch.side_effect = error

                with self.assertRaisesMessage(CommandError, "try again"):
                    self.close()

                self.assert_still_held()

    def test_a_refund_the_gateway_knows_is_left_to_the_sweep(self):
        for status in ("pending", "processed", "failed"):
            with self.subTest(status):
                self.gateway.refund.fetch.side_effect = None
                self.answers(status)

                with self.assertRaisesMessage(CommandError, "the gateway knows"):
                    self.close()

                self.assert_still_held()

    def test_done_does_not_take_a_held_row(self):
        with self.assertRaisesMessage(CommandError, "not an unresolved attempt"):
            call_command(
                "reconcile_refund_attempts", refund=self.held.pk, done=GATEWAY_ID
            )

    def test_a_listing_that_shows_the_id_refuses(self):
        self.gateway.payment.fetch_multiple_refund.return_value = {
            "items": [self.entity("processed", note="someone-else")]
        }

        with self.assertRaisesMessage(CommandError, "the gateway lists"):
            self.close()

        self.assert_still_held()

    def test_a_row_the_sweep_settles_meanwhile_is_left_alone(self):
        def listing(*args, **kwargs):
            Refund.objects.filter(pk=self.held.pk).update(
                status=Refund.Status.PROCESSED
            )
            return {"items": []}

        self.gateway.payment.fetch_multiple_refund.side_effect = listing

        with self.assertRaisesMessage(CommandError, "not recorded"):
            self.close()


class GuardTests(PendingRefundBase):
    def test_a_late_pending_answer_does_not_reattach_to_a_swept_row(self):
        def create(*args, **kwargs):
            self.lapse(Refund.objects.get(order=self.order))
            self.sweep()
            return self.entity("pending")

        self.gateway.refund.create.side_effect = create

        self.refund()

        refund = Refund.objects.get(order=self.order)
        self.assertEqual(
            (refund.status, refund.failure_code, refund.gateway_refund_id),
            ("failed", "reconcile_required", None),
        )

    def test_the_failure_of_another_gateway_refund_releases_nothing(self):
        def create(*args, **kwargs):
            Refund.objects.filter(order=self.order).update(gateway_refund_id=GATEWAY_ID)
            return self.entity("failed", gateway_id="rfnd_OTHER")

        self.gateway.refund.create.side_effect = create

        self.refund()

        self.assert_not_booked(Refund.objects.get(order=self.order))

    def test_a_refund_is_not_reported_unconfirmed_while_it_is_young(self):
        self.refund()
        self.answers(None)

        self.sweep()

        self.assertEqual(self.mails("not confirmed"), [])

    def test_a_recorded_pending_delivery_is_not_booked_when_capture_binds(self):
        self.webhook("refund.processed", "pending")

        with transaction.atomic():
            _reconcile_recorded_refunds(self.order, self.order.razorpay_payment_id)

        self.assertEqual(Refund.objects.filter(order=self.order).count(), 0)

    def test_a_held_refund_past_its_lease_still_blocks_a_return_approval(self):
        self.lapse(self.refund())
        returned = ReturnRequest.objects.create(order=self.order, reason_code="damaged")
        self.staff.is_superuser = True

        with self.assertRaisesMessage(ReturnTransitionRefused, "still in flight"):
            transition_return(
                self.request_by(),
                returned,
                from_status="requested",
                to_status="approved",
            )

    def test_an_id_stored_after_the_reconciler_picked_the_row_stops_the_lapse(self):
        refunds = []
        for number in (1, 2):
            self.order = self.captured_order()
            self.answers("pending", gateway_id=f"rfnd_H{number}")
            refund = self.refund(
                key=f"held-capture-{self.order.pk}-{self.order.razorpay_payment_id}"
            )
            self.lapse(refund)
            Refund.objects.filter(pk=refund.pk).update(gateway_refund_id=None)
            refunds.append(refund)
        lock = Refund.objects.select_for_update

        def answered_first(*args, **kwargs):
            Refund.objects.filter(pk=refunds[0].pk).update(gateway_refund_id="rfnd_H1")
            return lock(*args, **kwargs)

        with mock.patch.object(Refund.objects, "select_for_update", answered_first):
            reconcile_held_capture_refunds()

        refunds[0].refresh_from_db()
        self.assertEqual(refunds[0].status, "pending")
