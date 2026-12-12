"""Issue #110 R1+R2: refund/return notifications via the outbox, durable replay.

R1 pins run the REAL settle / transition_return paths (never direct enqueue)
and assert one outbox row + rendered mail. R2 pins inject enqueue failure at
money/transition sites: the operation commits, intent persists, replay
delivers exactly once, poison dead-letters with an alert after the bound.
On base (pre-PR) none of this existed: enqueue failure lost the mail (the
pre-existing ``outbox count == 0`` pins) and refund/return had no events.
"""

from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import RequestFactory, tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase
from orders.events import notify_transition
from orders.models import Order, Refund, ReturnRequest
from orders.refunds import _Reservation, _settle_refund
from orders.returns import transition_return


def _order(user, total="900.00", number="ORD-110-900", **kw):
    defaults = dict(
        user=user,
        full_name="Durable Buyer",
        phone="9876543210",
        address="12 Rose Lane",
        city="Mumbai",
        state="Maharashtra",
        pincode="400001",
        total_amount=Decimal(total),
        order_number=number,
    )
    defaults.update(kw)
    return Order.objects.create(**defaults)


@tag("notifications")
class RefundSettledNotificationTests(ApiTestCase):
    def setUp(self):
        self.finance = User.objects.create_user(
            "dur-fin", "durfin@example.com", "S3cure-Passphrase!"
        )
        self.finance.is_staff = True
        self.finance.save(update_fields=["is_staff"])

    def _settle(self, order, amount="100.00"):
        refund = Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="durability pin",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            actor=self.finance,
        )
        request = RequestFactory().post("/")
        request.user = self.finance
        return _settle_refund(
            reservation=_Reservation(
                refund=refund,
                order=order,
                remaining=order.refundable_remaining,
                replayed=False,
            ),
            gateway_refund_id="rfnd_DUR110",
            request=request,
            source="test",
            on_settled=None,
        )

    def _captured(self, user):
        return _order(
            user,
            status="confirmed",
            payment_status="captured",
            paid_at=timezone.now(),
            razorpay_order_id="order_DUR110",
            razorpay_payment_id="pay_DUR110",
        )

    def test_settle_enqueues_exactly_one_refund_mail(self):
        buyer = self.make_user("dur-buyer")
        order = self._captured(buyer)
        receipt = self._settle(order)
        self.assertEqual(receipt.refund.status, "processed")
        rows = NotificationOutbox.objects.filter(event_type="refund.settled")
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.payload["refund"]["pk"], receipt.refund.pk)
        self.assertEqual(row.payload["order"]["pk"], order.pk)
        self.assertEqual(
            NotificationIntent.objects.get().status, NotificationIntent.Status.DONE
        )
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, [buyer.email])
        self.assertEqual(
            msg.subject,
            f"Your Cartwright order {order.order_number} refund has been settled",
        )
        self.assertIn("Your refund has been settled!", msg.body)
        self.assertIn(f"Order number: {order.order_number}", msg.body)
        self.assertIn("Refund amount: 100.00", msg.body)

    def test_settle_enqueue_failure_still_settles_then_replays_once(self):
        buyer = self.make_user("dur-buyer2")
        order = self._captured(buyer)
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            receipt = self._settle(order)
        self.assertEqual(receipt.refund.status, "processed")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        intent = NotificationIntent.objects.get(event_type="refund.settled")
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.delivered, result.failed, result.dead), (1, 0, 0))
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 1
        )
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        again = notifications.replay_pending_notification_intents()
        self.assertEqual(again.examined, 0)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 1
        )
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)


@tag("notifications")
class ReturnNotificationTests(ApiTestCase):
    def _return(self, user, number="ORD-110-RET"):
        order = _order(user, number=number, payment_status="pending")
        rr = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status="requested"
        )
        request = RequestFactory().post("/")
        request.user = user
        return order, rr, request

    def test_approved_then_received_each_mail_once(self):
        buyer = self.make_user("ret-buyer")
        order, rr, request = self._return(buyer)
        transition_return(request, rr, from_status="requested", to_status="approved")
        rr.refresh_from_db()
        self.assertEqual(rr.status, "approved")
        transition_return(request, rr, from_status="approved", to_status="received")
        rr.refresh_from_db()
        self.assertEqual(rr.status, "received")
        self.assertIsNotNone(rr.received_at)
        approved = NotificationOutbox.objects.filter(event_type="return.approved")
        received = NotificationOutbox.objects.filter(event_type="return.received")
        self.assertEqual(approved.count(), 1)
        self.assertEqual(received.count(), 1)
        self.assertEqual(approved.get().payload["return_request"]["pk"], rr.pk)
        self.assertEqual(notifications.drain_notifications().sent, 2)
        self.assertEqual(len(mail.outbox), 2)
        by_subject = {m.subject: m for m in mail.outbox}
        approved_mail = by_subject[
            f"Your Cartwright order {order.order_number} return was approved"
        ]
        received_mail = by_subject[
            f"Your Cartwright order {order.order_number} return was received"
        ]
        for msg in (approved_mail, received_mail):
            self.assertEqual(msg.to, [buyer.email])
            self.assertIn(f"Order number: {order.order_number}", msg.body)
        self.assertIn("Your return was approved!", approved_mail.body)
        self.assertIn("We received your return!", received_mail.body)

    def test_approved_enqueue_failure_never_refuses_transition(self):
        buyer = self.make_user("ret-buyer2")
        order, rr, request = self._return(buyer, number="ORD-110-RET2")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            transition_return(
                request, rr, from_status="requested", to_status="approved"
            )
        rr.refresh_from_db()
        self.assertEqual(rr.status, "approved")
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        intent = NotificationIntent.objects.get(event_type="return.approved")
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(
            notifications.replay_pending_notification_intents().delivered, 1
        )
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="return.approved").count(), 1
        )


@tag("notifications")
class DurableIntentReplayTests(ApiTestCase):
    def test_transition_enqueue_failure_replays_exactly_once(self):
        buyer = self.make_user("dur-trans")
        order = _order(buyer, number="ORD-110-TR")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            notify_transition(order, "confirmed", "shipped")
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        intent = NotificationIntent.objects.get(event_type="order.shipped")
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(
            notifications.replay_pending_notification_intents().delivered, 1
        )
        self.assertEqual(notifications.replay_pending_notification_intents().examined, 0)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_poison_context_dead_letters_after_bound_with_alert(self):
        buyer = self.make_user("dur-poison")
        order = _order(buyer, number="ORD-110-POISON")
        intent = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID,
            {"order": order, "note": "x" * 201},
        )
        self.assertIsNotNone(intent)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(intent.attempts, 1)
        self.assertTrue(intent.last_error.startswith("NotificationPayloadError:"))
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        with mock.patch("ops.alerts.notify_background_job_failure") as alert:
            for _ in range(10):
                notifications.replay_pending_notification_intents()
                intent.refresh_from_db()
                if intent.status == NotificationIntent.Status.DEAD:
                    break
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, notifications.DEFAULT_INTENT_MAX_ATTEMPTS)
        self.assertEqual(alert.call_count, 1)
        self.assertIn("dead-lettered", alert.call_args.args[0])
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        # Dead is terminal: further replays examine nothing.
        self.assertEqual(notifications.replay_pending_notification_intents().examined, 0)

    def test_new_events_have_handlers_and_templates_render(self):
        for event_type, template in [
            (AuditEvent.EventType.REFUND_SETTLED, "refund_settled"),
            (AuditEvent.EventType.RETURN_APPROVED, "return_approved"),
            (AuditEvent.EventType.RETURN_RECEIVED, "return_received"),
        ]:
            with self.subTest(event_type=event_type):
                self.assertNotIn(event_type, notifications.events_without_handler())
                from django.template.loader import get_template

                get_template(f"emails/{template}.txt")
