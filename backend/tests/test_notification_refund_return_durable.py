"""Issue #110 R1+R2: refund/return notifications via the outbox, durable replay.

R1 pins run the REAL settle / transition_return paths (never direct enqueue)
and assert one outbox row + rendered mail. R2 pins inject enqueue failure at
money/transition sites: the operation commits, intent persists, replay
delivers exactly once, poison dead-letters with an alert after the bound.
On base (pre-PR) none of this existed: enqueue failure lost the mail (the
pre-existing ``outbox count == 0`` pins) and refund/return had no events.
"""

import threading
from contextlib import suppress
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import caches
from django.db import close_old_connections, connection
from django.test import RequestFactory, TransactionTestCase, override_settings, tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase
from ops import alerts
from orders.events import notify_transition
from orders.models import Order, Refund, ReturnRequest
from orders.refunds import _Reservation, _settle_refund
from orders.returns import transition_return


def _order(user, total="900.00", number="ORD-110-900", **kw):
    defaults = {
        "user": user,
        "full_name": "Durable Buyer",
        "phone": "9876543210",
        "address": "12 Rose Lane",
        "city": "Mumbai",
        "state": "Maharashtra",
        "pincode": "400001",
        "total_amount": Decimal(total),
        "order_number": number,
    }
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

    def _settle(self, order, amount="100.00", gateway_id="rfnd_DUR110"):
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
            gateway_refund_id=gateway_id,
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
        self.assertTrue(row.payload["refund_amount"].startswith("100.00 "))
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

    def test_two_equal_refunds_two_mails_replay_and_echo_still_one_each(self):
        # Devin #194: occurrence distinguishes equal-value refunds end to end.
        buyer = self.make_user("dur-two-refunds")
        order = self._captured(buyer)
        self._settle(order, gateway_id="rfnd_A110")
        self._settle(order, gateway_id="rfnd_B110")
        rows = NotificationOutbox.objects.filter(event_type="refund.settled")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(
            NotificationIntent.objects.filter(event_type="refund.settled").count(),
            2,
        )
        self.assertEqual(
            set(
                NotificationIntent.objects.filter(
                    event_type="refund.settled"
                ).values_list("occurrence", flat=True)
            ),
            {"rfnd_A110", "rfnd_B110"},
        )
        # Replays/echoes for either gateway id add nothing.
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )
        notifications.enqueue_durable(
            AuditEvent.EventType.REFUND_SETTLED,
            {"order": order, "refund_amount": "100.00 INR"},
            occurrence="rfnd_A110",
        )
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 2
        )
        self.assertEqual(notifications.drain_notifications().sent, 2)
        self.assertEqual(len(mail.outbox), 2)

    def test_settle_enqueue_failure_still_settles_then_replays_once(self):
        buyer = self.make_user("dur-buyer2")
        order = self._captured(buyer)
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            with self.assertLogs("common.notifications", level="WARNING") as logs:
                receipt = self._settle(order)
        joined = "\n".join(logs.output)
        self.assertRegex(
            joined,
            r"(?m)^ERROR:common\.notifications:notification enqueue failed; "
            r"intent persisted for replay event=",
        )
        self.assertRegex(
            joined,
            r"(?m)^WARNING:common\.notifications:notification intent enqueue "
            r"failed, will replay pk=",
        )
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
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_poison_context_dead_letters_after_bound_with_alert(self):
        buyer = self.make_user("dur-poison")
        order = _order(buyer, number="ORD-110-POISON")
        order2 = _order(buyer, number="ORD-110-POISON2")
        intent = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID,
            {"order": order, "note": "x" * 201},
        )
        intent2 = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_SHIPPED,
            {"order": order2, "note": "y" * 201},
        )
        for row in (intent, intent2):
            row.refresh_from_db()
            self.assertEqual(row.status, NotificationIntent.Status.PENDING)
            self.assertEqual(row.attempts, 1)
            self.assertTrue(row.last_error.startswith("NotificationPayloadError:"))
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        with mock.patch.object(alerts, "notify_background_job_failure") as alert:
            results = [
                notifications.replay_pending_notification_intents() for _ in range(3)
            ]
            self.assertEqual([r.dead for r in results], [0, 0, 0])
            # PR194-delta1: dead-letter alert defers out of the TestCase atomic.
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertLogs("common.notifications", level="ERROR") as logs:
                    final = notifications.replay_pending_notification_intents()
            self.assertRegex(
                "\n".join(logs.output),
                r"(?m)^ERROR:common\.notifications:notification intent "
                r"dead-lettered pk=",
            )
        self.assertEqual(final.dead, 2)
        self.assertEqual(final.examined, 2)
        for row in (intent, intent2):
            row.refresh_from_db()
            self.assertEqual(row.status, NotificationIntent.Status.DEAD)
            self.assertEqual(row.attempts, 5)
        self.assertEqual(alert.call_count, 2)
        # Round 4: the alert payload is ops-triaged external contract —
        # pin its exact pk/event/attempts prefix (error suffix follows).
        prefixes = {
            f"notification outbox row {row.pk} (event {row.event_type!r}) was "
            "dead-lettered after 5 attempt(s):"
            for row in (intent, intent2)
        }
        actual_prefixes = {
            call.args[0].rsplit("attempt(s):", 1)[0] + "attempt(s):"
            for call in alert.call_args_list
        }
        self.assertEqual(actual_prefixes, prefixes)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )

    def test_intent_bound_setting_and_write_failure(self):
        from django.test import override_settings

        buyer = self.make_user("dur-bound")
        order = _order(buyer, number="ORD-110-BOUND")
        with override_settings(NOTIFICATION_INTENT_MAX_ATTEMPTS=2):
            intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_PAID,
                {"order": order, "note": "z" * 201},
            )
            with mock.patch.object(alerts, "notify_background_job_failure") as alert:
                with self.captureOnCommitCallbacks(execute=True):
                    result = notifications.replay_pending_notification_intents()
            self.assertEqual(result.dead, 1)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, 2)
        self.assertEqual(alert.call_count, 1)
        # Intent-write failure: returns None, logs ERROR, enqueues nothing.
        with mock.patch.object(
            NotificationIntent.objects,
            "get_or_create",
            side_effect=RuntimeError("db write refused"),
        ):
            with self.assertLogs("common.notifications", level="ERROR") as logs:
                result_none = notifications.enqueue_durable(
                    AuditEvent.EventType.ORDER_PAID, {"order": order}
                )
        self.assertIsNone(result_none)
        self.assertRegex(
            "\n".join(logs.output),
            r"(?m)^ERROR:common\.notifications:notification intent could not "
            r"be persisted event=",
        )

    def test_unknown_event_intent_dead_letters_with_reason(self):
        intent = NotificationIntent.objects.create(
            event_type="order.teleported", payload={"order": {"pk": 1}}
        )
        for _ in range(5):
            notifications.replay_pending_notification_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(
            intent.last_error,
            "LookupError: no notification registered for 'order.teleported'",
        )

    def test_crash_after_claim_at_bound_dead_letters_exactly_at_max(self):
        # PR194-delta2 P3: claim spends attempt 5, crash before enqueue;
        # entry cap dead-letters at 5 with no 6th claim/enqueue.
        buyer = self.make_user("dur-bound-crash")
        order = _order(buyer, number="ORD-110-BOUNDCRASH")
        payload = notifications.serialize_context({"order": order})
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload, None
            ),
            payload=payload,
            attempts=4,
            last_error="RuntimeError: outbox down",
        )
        with mock.patch.object(notifications, "enqueue", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                notifications.replay_pending_notification_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(intent.attempts, 5)
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("still down")
        ) as enqueue:
            with mock.patch.object(alerts, "notify_background_job_failure") as alert:
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertLogs("common.notifications", level="ERROR") as logs:
                        result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.dead), (1, 1))
        self.assertRegex("\n".join(logs.output), r"dead-lettered pk=\d+ .*attempts=5")
        self.assertEqual(enqueue.call_count, 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(alert.call_count, 1)
        # Success path at the bound: one claim delivers, attempts stay at MAX.
        order2 = _order(buyer, number="ORD-110-BOUNDOK")
        payload2 = notifications.serialize_context({"order": order2})
        intent2 = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload2, None
            ),
            payload=payload2,
            attempts=4,
        )
        ok = notifications.replay_pending_notification_intents()
        self.assertEqual((ok.delivered, ok.dead), (1, 0))
        intent2.refresh_from_db()
        self.assertEqual(intent2.status, NotificationIntent.Status.DONE)
        self.assertEqual(intent2.attempts, 5)

    def test_final_enqueue_success_then_crash_stamps_done_not_dead(self):
        # PR194-delta3: final claim enqueues, worker dies before DONE stamp;
        # next sweep stamps DONE from the outbox row, never false-DEAD.
        buyer = self.make_user("dur-final-crash")
        order = _order(buyer, number="ORD-110-FINALCRASH")
        payload = notifications.serialize_context({"order": order})
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload, None
            ),
            payload=payload,
            attempts=4,
            last_error="RuntimeError: outbox down",
        )
        with mock.patch.object(
            notifications, "_mark_intent_done", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                notifications.replay_pending_notification_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        with mock.patch.object(notifications, "enqueue") as enqueue:
            with mock.patch.object(alerts, "notify_background_job_failure") as alert:
                result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 1, 0))
        self.assertEqual(enqueue.call_count, 0)
        self.assertEqual(alert.call_count, 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(intent.last_error, "")
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_overlapping_sweep_at_cap_does_not_false_dead_letter(self):
        # PR194-delta3: concurrent sweep reads attempts==MAX while the final
        # attempt's enqueue landed but its DONE stamp has not.
        buyer = self.make_user("dur-overlap")
        order = _order(buyer, number="ORD-110-OVERLAP")
        payload = notifications.serialize_context({"order": order})
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload, None
            ),
            payload=payload,
            attempts=5,
            last_error="RuntimeError: outbox down",
        )
        notifications.enqueue(str(AuditEvent.EventType.ORDER_SHIPPED), {"order": order})
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        with mock.patch.object(notifications, "enqueue") as enqueue:
            with mock.patch.object(alerts, "notify_background_job_failure") as alert:
                result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 1, 0))
        self.assertEqual(enqueue.call_count, 0)
        self.assertEqual(alert.call_count, 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(NotificationOutbox.objects.count(), 1)

    def test_crash_after_claim_at_cap_preserves_final_error(self):
        # PR194-delta3: entry-cap DEAD keeps the real final failure text,
        # never overwrites it with "attempts exhausted".
        buyer = self.make_user("dur-keep-error")
        order = _order(buyer, number="ORD-110-KEEPERR")
        payload = notifications.serialize_context({"order": order})
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload, None
            ),
            payload=payload,
            attempts=4,
            last_error="RuntimeError: still down",
        )
        with mock.patch.object(notifications, "enqueue", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                notifications.replay_pending_notification_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(intent.last_error, "RuntimeError: still down")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("must not run")
        ) as enqueue:
            with mock.patch.object(alerts, "notify_background_job_failure") as alert:
                with self.captureOnCommitCallbacks(execute=True):
                    result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.dead), (1, 1))
        self.assertEqual(enqueue.call_count, 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(intent.last_error, "RuntimeError: still down")
        self.assertEqual(alert.call_count, 1)
        self.assertEqual(NotificationOutbox.objects.count(), 0)

    def _intent_and_row(
        self, buyer, suffix, row_status=None, row_expires_at=None, intent_attempts=0
    ):
        order = _order(buyer, number=f"ORD-110-S1{suffix}")
        payload = notifications.serialize_context({"order": order})
        event_type = AuditEvent.EventType.ORDER_SHIPPED
        row = notifications.enqueue(str(event_type), {"order": order})
        updates = {}
        if row_status is not None:
            updates["status"] = row_status
        if row_expires_at is not None:
            updates["expires_at"] = row_expires_at
        if updates:
            NotificationOutbox.objects.filter(pk=row.pk).update(**updates)
            row.refresh_from_db()
        intent = NotificationIntent.objects.create(
            event_type=event_type,
            dedup_key=notifications._dedup_key(event_type, payload, None),
            payload=payload,
            attempts=intent_attempts,
        )
        return order, row, intent

    def test_exhausted_intent_with_dead_outbox_row_dead_letters_not_done(self):
        # S1/R2: a DEAD dedup row must not stamp the exhausted intent DONE.
        buyer = self.make_user("s1-dead-cap")
        _order_obj, row, intent = self._intent_and_row(
            buyer,
            "DEADCAP",
            row_status=NotificationOutbox.Status.DEAD,
            intent_attempts=5,
        )
        with mock.patch.object(alerts, "notify_background_job_failure") as alert:
            with self.captureOnCommitCallbacks(execute=True):
                result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 0, 1))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "dead")
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(alert.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "dead")
        self.assertEqual(len(mail.outbox), 0)

    def test_exhausted_intent_with_expired_outbox_row_dead_letters_not_done(self):
        buyer = self.make_user("s1-expired-cap")
        _order_obj, row, intent = self._intent_and_row(
            buyer,
            "EXPCAP",
            row_expires_at=timezone.now() - timedelta(minutes=5),
            intent_attempts=5,
        )
        with mock.patch.object(alerts, "notify_background_job_failure") as alert:
            with self.captureOnCommitCallbacks(execute=True):
                result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 0, 1))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "dead")
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(alert.call_count, 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_exhausted_intent_with_sent_live_outbox_row_stamps_done(self):
        # PR194-delta3 preserved, live-row form: SENT + unexpired is delivery.
        buyer = self.make_user("s1-sent-cap")
        _order_obj, row, intent = self._intent_and_row(
            buyer,
            "SENTCAP",
            row_status=NotificationOutbox.Status.SENT,
            intent_attempts=5,
        )
        with mock.patch.object(alerts, "notify_background_job_failure") as alert:
            result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 1, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "done")
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(alert.call_count, 0)

    def test_replay_dedup_onto_dead_row_fails_then_dead_letters(self):
        # S1/R2 dedup path: enqueue() returns None over the DEAD row; the
        # attempt must fail (retryable) and dead-letter at the intent bound.
        buyer = self.make_user("s1-dead-dedup")
        _order_obj, row, intent = self._intent_and_row(
            buyer, "DEADDUP", row_status=NotificationOutbox.Status.DEAD
        )
        with mock.patch.object(alerts, "notify_background_job_failure") as alert:
            with self.captureOnCommitCallbacks(execute=True):
                first = notifications.replay_pending_notification_intents()
                self.assertEqual(
                    (first.examined, first.delivered, first.failed, first.dead),
                    (1, 0, 1, 0),
                )
                intent.refresh_from_db()
                self.assertEqual(intent.status, "pending")
                self.assertEqual(intent.attempts, 1)
                self.assertIn(
                    "LookupError: no live notification outbox row",
                    intent.last_error,
                )
                last = first
                for _ in range(4):
                    last = notifications.replay_pending_notification_intents()
        self.assertEqual((last.failed, last.dead), (0, 1))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "dead")
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(alert.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "dead")
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_replay_dedup_onto_expired_row_fails_not_done(self):
        buyer = self.make_user("s1-expired-dedup")
        _order_obj, row, intent = self._intent_and_row(
            buyer,
            "EXPDUP",
            row_expires_at=timezone.now() - timedelta(minutes=5),
        )
        result = notifications.replay_pending_notification_intents()
        self.assertEqual(
            (result.examined, result.delivered, result.failed, result.dead),
            (1, 0, 1, 0),
        )
        intent.refresh_from_db()
        self.assertEqual(intent.status, "pending")
        self.assertEqual(intent.attempts, 1)
        self.assertIn("LookupError: no live notification outbox row", intent.last_error)
        self.assertEqual(len(mail.outbox), 0)

    def test_enqueue_durable_dedup_onto_dead_row_stays_pending(self):
        buyer = self.make_user("s1-dead-durable")
        order = _order(buyer, number="ORD-110-S1DEADDUR")
        row = notifications.enqueue(
            str(AuditEvent.EventType.ORDER_SHIPPED), {"order": order}
        )
        NotificationOutbox.objects.filter(pk=row.pk).update(
            status=NotificationOutbox.Status.DEAD
        )
        with self.assertLogs("common.notifications", level="ERROR") as logs:
            intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
            )
        self.assertIn("no live notification outbox row", "\n".join(logs.output))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "pending")
        self.assertEqual(intent.attempts, 1)
        self.assertIn("LookupError: no live notification outbox row", intent.last_error)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_dead_row_operator_retry_then_replay_succeeds_idempotently(self):
        buyer = self.make_user("s1-retry-ok")
        _order_obj, row, intent = self._intent_and_row(
            buyer, "RETRYOK", row_status=NotificationOutbox.Status.DEAD
        )
        first = notifications.replay_pending_notification_intents()
        self.assertEqual((first.delivered, first.failed), (0, 1))
        retried = notifications.retry_dead_notifications(
            event_type=str(AuditEvent.EventType.ORDER_SHIPPED)
        )
        self.assertEqual((retried.requeued, retried.expired), (1, 0))
        second = notifications.replay_pending_notification_intents()
        self.assertEqual((second.delivered, second.failed, second.dead), (1, 0, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.status, "done")
        self.assertEqual(intent.attempts, 2)
        # Idempotent replay: DONE intents are never re-examined or resent.
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )
        self.assertEqual(notifications.drain_notifications().sent, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(NotificationOutbox.objects.count(), 1)

    def test_enqueue_durable_twice_one_intent_one_row_one_mail(self):
        buyer = self.make_user("s1-idem")
        order = _order(buyer, number="ORD-110-S1IDEM")
        first = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID, {"order": order}
        )
        first.refresh_from_db()
        self.assertEqual(first.status, "done")
        second = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID, {"order": order}
        )
        self.assertEqual(second.pk, first.pk)
        second.refresh_from_db()
        self.assertEqual(second.status, "done")
        self.assertEqual(NotificationIntent.objects.count(), 1)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(
            notifications.replay_pending_notification_intents().examined, 0
        )
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(notifications.drain_notifications().sent, 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_replay_counters_and_batch_bounds(self):
        from django.test import override_settings

        buyer = self.make_user("dur-count")
        orders = [_order(buyer, number=f"ORD-110-C{i}") for i in range(2)]
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            for order in orders:
                notifications.enqueue_durable(
                    AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
                )
        self.assertEqual(
            NotificationIntent.objects.filter(
                status=NotificationIntent.Status.PENDING
            ).count(),
            2,
        )
        # Explicit batch bound: only the oldest intent is examined.
        bounded = notifications.replay_pending_notification_intents(batch_size=1)
        self.assertEqual(bounded.examined, 1)
        self.assertEqual(bounded.delivered, 1)
        self.assertEqual(type(bounded).__name__, "IntentReplayResult")
        # Setting bound: same one-row limit via the drain batch setting.
        with override_settings(NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE=1):
            order3 = _order(buyer, number="ORD-110-C3")
            with mock.patch.object(
                notifications, "enqueue", side_effect=RuntimeError("outbox down")
            ):
                notifications.enqueue_durable(
                    AuditEvent.EventType.ORDER_SHIPPED, {"order": order3}
                )
            # Two PENDING now; a setting-bounded replay examines exactly one.
            self.assertEqual(
                NotificationIntent.objects.filter(
                    status=NotificationIntent.Status.PENDING
                ).count(),
                2,
            )
            got = notifications.replay_pending_notification_intents()
            self.assertEqual(got.examined, 1)
        # Failure counters across a mixed pass.
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("still down")
        ):
            failed_pass = notifications.replay_pending_notification_intents()
        self.assertEqual(failed_pass.examined, failed_pass.failed)
        self.assertGreaterEqual(failed_pass.failed, 1)
        done_pass = notifications.replay_pending_notification_intents()
        self.assertEqual(done_pass.delivered, done_pass.examined)
        self.assertEqual(done_pass.failed, 0)
        for row in NotificationIntent.objects.filter(event_type="order.shipped"):
            row.refresh_from_db()
            if row.status == NotificationIntent.Status.DONE:
                self.assertEqual(row.last_error, "")

    def test_replay_command_delivers_pending_intent(self):
        from io import StringIO

        from django.core.management import call_command

        buyer = self.make_user("dur-cmd")
        order = _order(buyer, number="ORD-110-CMD")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
            )
        out = StringIO()
        call_command("replay_notification_intents", stdout=out)
        self.assertIn("delivered 1", out.getvalue())
        self.assertIn("examined 1", out.getvalue())
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="order.shipped").count(), 1
        )

    def test_replay_command_batch_size_flag_limits_pass(self):
        # Round 4: --batch-size is parsed by the command's own argparse
        # (type=positive_int) and forwarded — proven pin, auditor-verified.
        from io import StringIO

        from django.core.management import call_command

        buyer = self.make_user("dur-cmd-batch")
        intents = []
        for i in (1, 2):
            order = _order(buyer, number=f"ORD-110-CMDB{i}")
            with mock.patch.object(
                notifications, "enqueue", side_effect=RuntimeError("outbox down")
            ):
                intents.append(
                    notifications.enqueue_durable(
                        AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
                    )
                )
        out = StringIO()
        call_command("replay_notification_intents", "--batch-size", "1", stdout=out)
        self.assertIn("examined 1", out.getvalue())
        for row in intents:
            row.refresh_from_db()
        statuses = sorted(row.status for row in intents)
        self.assertEqual(
            statuses,
            [NotificationIntent.Status.DONE, NotificationIntent.Status.PENDING],
        )

    def test_replay_default_cap_and_created_at_tiebreak(self):
        buyer = self.make_user("dur-cap")
        order = _order(buyer, number="ORD-110-CAP")
        payload = notifications.serialize_context({"order": order})
        NotificationIntent.objects.bulk_create(
            NotificationIntent(
                event_type="order.paid",
                dedup_key=f"cap-{i}",
                payload=payload,
            )
            for i in range(101)
        )
        result = notifications.replay_pending_notification_intents()
        self.assertEqual(result.examined, 100)
        self.assertEqual(result.delivered, 100)

    def test_replay_tiebreak_same_created_at_by_pk(self):
        buyer = self.make_user("dur-tie")
        order = _order(buyer, number="ORD-110-TIE")
        payload = notifications.serialize_context({"order": order})
        intents = NotificationIntent.objects.bulk_create(
            [
                NotificationIntent(
                    event_type="order.paid", dedup_key="tie-a", payload=payload
                ),
                NotificationIntent(
                    event_type="order.paid", dedup_key="tie-b", payload=payload
                ),
            ]
        )
        same = timezone.now()
        NotificationIntent.objects.all().update(created_at=same)
        result = notifications.replay_pending_notification_intents(batch_size=1)
        self.assertEqual(result.delivered, 1)
        intents[0].refresh_from_db()
        intents[1].refresh_from_db()
        self.assertEqual(intents[0].status, NotificationIntent.Status.DONE)
        self.assertEqual(intents[1].status, NotificationIntent.Status.PENDING)

    def test_replay_orders_by_created_at_not_pk(self):
        from datetime import timedelta

        buyer = self.make_user("dur-order")
        first = _order(buyer, number="ORD-110-ORD1")
        second = _order(buyer, number="ORD-110-ORD2")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            a = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_SHIPPED, {"order": first}
            )
            b = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_SHIPPED, {"order": second}
            )
        NotificationIntent.objects.filter(pk=a.pk).update(
            created_at=timezone.now() + timedelta(hours=1)
        )
        NotificationIntent.objects.filter(pk=b.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        result = notifications.replay_pending_notification_intents(batch_size=1)
        self.assertEqual(result.delivered, 1)
        b.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual(b.status, NotificationIntent.Status.DONE)
        self.assertEqual(a.status, NotificationIntent.Status.PENDING)

    def test_handler_passthrough_and_missing_order_labels(self):
        buyer = self.make_user("dur-label")
        order = _order(buyer, number="ORD-110-LBL")
        refund = Refund.objects.create(
            order=order,
            amount=Decimal("10.00"),
            reason="label pin",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
        )
        rr = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status="approved"
        )
        cases = [
            (AuditEvent.EventType.REFUND_SETTLED, {"refund": refund}),
            (AuditEvent.EventType.RETURN_APPROVED, {"return_request": rr}),
            (AuditEvent.EventType.RETURN_RECEIVED, {"return_request": rr}),
        ]
        for event_type, extra in cases:
            with self.subTest(event_type=event_type):
                # S1/R1: missing order raises UnresolvableNotification; the
                # legacy dispatch path logs it at ERROR and still never raises.
                with self.assertLogs("common.notifications", level="ERROR") as logs:
                    notifications.dispatch(event_type, {})
                output = "\n".join(logs.output)
                self.assertIn(
                    f"Notification dispatch failed for event {event_type}", output
                )
                self.assertIn(
                    f"UnresolvableNotification: dispatch {event_type}: "
                    "missing order in context",
                    output,
                )
                captured = {}

                def fake_send(
                    template, context, subject, recipient, captured=captured, **kw
                ):
                    captured.update(context)

                with mock.patch.object(notifications, "send_email", fake_send):
                    notifications._EVENT_HANDLERS[event_type]({"order": order, **extra})
                for key, value in extra.items():
                    self.assertIs(captured[key], value)

    def test_bookkeeping_failures_never_raise_into_caller(self):
        # Devin #194: DONE-stamp and failure-record writes failing must not
        # escape enqueue_durable into the caller's money transaction.
        from django.db.models.query import QuerySet

        buyer = self.make_user("dur-book")
        order = _order(buyer, number="ORD-110-BOOK")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_PAID, {"order": order}
            )
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        # DONE stamp fails: enqueue succeeded (outbox row exists), no raise,
        # intent stays PENDING; replay then marks DONE with no second row.
        with mock.patch.object(
            QuerySet, "update", side_effect=RuntimeError("statement timeout")
        ):
            again = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_PAID, {"order": order}
            )
        self.assertEqual(again.pk, intent.pk)
        again.refresh_from_db()
        self.assertEqual(again.status, NotificationIntent.Status.PENDING)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="order.paid").count(), 1
        )
        with mock.patch.object(
            QuerySet, "update", side_effect=RuntimeError("statement timeout")
        ):
            blocked = notifications.replay_pending_notification_intents()
        self.assertEqual(blocked.delivered, 0)
        self.assertEqual(
            notifications.replay_pending_notification_intents().delivered, 1
        )
        again.refresh_from_db()
        self.assertEqual(again.status, NotificationIntent.Status.DONE)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="order.paid").count(), 1
        )
        # Failure-record fails: enqueue raises AND the bookkeeping update
        # raises; enqueue_durable still returns the intent, never raises.
        order2 = _order(buyer, number="ORD-110-BOOK2")
        with (
            mock.patch.object(
                notifications, "enqueue", side_effect=RuntimeError("outbox down")
            ),
            mock.patch.object(
                QuerySet, "update", side_effect=RuntimeError("statement timeout")
            ),
        ):
            failed_intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_PAID, {"order": order2}
            )
        self.assertIsNotNone(failed_intent)
        failed_intent.refresh_from_db()
        self.assertEqual(failed_intent.status, NotificationIntent.Status.PENDING)

    def test_health_dead_letter_count_literal(self):
        from ops.services import get_health

        NotificationOutbox.objects.create(
            event_type="order.paid", dedup_key="health-dead-110", status="dead"
        )
        NotificationIntent.objects.create(
            event_type="order.paid",
            dedup_key="health-dead-intent-110",
            status="dead",
        )
        NotificationIntent.objects.create(
            event_type="order.paid",
            dedup_key="health-pending-1",
            status="pending",
        )
        data = get_health()
        self.assertEqual(data["checks"]["notification_dead_letters"], 2)
        self.assertEqual(data["checks"]["notification_dead_letter_outbox"], 1)
        self.assertEqual(data["checks"]["notification_dead_letter_intents"], 1)
        self.assertEqual(data["checks"]["notification_pending_intents"], 1)
        with mock.patch.object(
            Order.objects, "filter", side_effect=Exception("db gone")
        ):
            down = get_health()
        self.assertEqual(down["checks"]["notification_dead_letters"], 0)
        self.assertEqual(down["checks"]["notification_pending_intents"], 0)
        # S2: the same key set degrades to zeros/false -- no notification query
        # runs once the database probe already failed.
        self.assertFalse(down["checks"]["notification_outbox_healthy"])
        for key in (
            "notification_dead_letter_outbox",
            "notification_dead_letter_intents",
            "notification_failed_backoff",
            "notification_expired_undelivered",
            "notification_oldest_pending_intent_age_seconds",
        ):
            with self.subTest(check=key):
                self.assertEqual(down["checks"][key], 0)

    def test_immediate_success_clears_prior_error(self):
        buyer = self.make_user("dur-clear")
        order = _order(buyer, number="ORD-110-CLEAR")
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            intent = notifications.enqueue_durable(
                AuditEvent.EventType.ORDER_PAID, {"order": order}
            )
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
        self.assertNotEqual(intent.last_error, "")
        again = notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID, {"order": order}
        )
        self.assertEqual(again.pk, intent.pk)
        again.refresh_from_db()
        self.assertEqual(again.status, NotificationIntent.Status.DONE)
        self.assertEqual(again.last_error, "")
        self.assertIsNone(again.occurrence)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="order.paid").count(), 1
        )

    def test_replay_counters_two_in_one_pass(self):
        buyer = self.make_user("dur-two")
        orders = [_order(buyer, number=f"ORD-110-TWO{i}") for i in range(2)]
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            for order in orders:
                notifications.enqueue_durable(
                    AuditEvent.EventType.ORDER_DELIVERED, {"order": order}
                )
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("still down")
        ):
            failed_pass = notifications.replay_pending_notification_intents()
        self.assertEqual(
            (failed_pass.examined, failed_pass.failed, failed_pass.dead), (2, 2, 0)
        )
        done_pass = notifications.replay_pending_notification_intents()
        self.assertEqual((done_pass.examined, done_pass.delivered), (2, 2))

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

    def test_intent_max_attempts_declared_in_settings_and_env_example(self):
        # PR194-delta1 P3: the knob code reads must be declared like its siblings.
        import importlib

        settings_module = importlib.import_module("config.settings")
        self.assertIn("NOTIFICATION_INTENT_MAX_ATTEMPTS", vars(settings_module))
        self.assertEqual(settings.NOTIFICATION_INTENT_MAX_ATTEMPTS, 5)
        # Documented in either template: essentials in .env.example, the
        # optional knobs in the override-only .env.reference.
        env_text = "\n".join(
            (settings.BASE_DIR / name).read_text(encoding="utf-8")
            for name in (".env.example", ".env.reference")
        )
        self.assertIn("NOTIFICATION_INTENT_MAX_ATTEMPTS=5", env_text)

    def test_health_reports_pending_intent_count_without_gating_status(self):
        from ops.services import get_health

        NotificationIntent.objects.create(
            event_type="order.paid", dedup_key="health-pending-a"
        )
        NotificationIntent.objects.create(
            event_type="order.paid", dedup_key="health-pending-b"
        )
        NotificationIntent.objects.create(
            event_type="order.paid", dedup_key="health-dead-194", status="dead"
        )
        data = get_health()
        self.assertIn("notification_pending_intents", data["checks"])
        self.assertEqual(data["checks"]["notification_pending_intents"], 2)
        self.assertEqual(data["checks"]["notification_dead_letters"], 1)
        # S2 split: the one DEAD row is an intent, none is an outbox row, and a
        # fresh unleased pending intent is reported without gating status.
        self.assertEqual(data["checks"]["notification_dead_letter_outbox"], 0)
        self.assertEqual(data["checks"]["notification_dead_letter_intents"], 1)
        self.assertLess(
            data["checks"]["notification_oldest_pending_intent_age_seconds"], 300
        )
        self.assertEqual(data["status"], "ok")


@tag("notifications")
class DeadLetterAlertTransactionTests(TransactionTestCase):
    # PR194-delta1 P1: the dead-letter OPS alert must never SMTP inside an atomic block.
    reset_sequences = True

    def setUp(self):
        self.finance = User.objects.create_user(
            "p194-fin", "p194fin@example.com", "S3cure-Passphrase!"
        )
        self.finance.is_staff = True
        self.finance.save(update_fields=["is_staff"])
        caches["alerts"].clear()

    def _captured(self, user, number):
        return _order(
            user,
            status="confirmed",
            payment_status="captured",
            paid_at=timezone.now(),
            razorpay_order_id=f"order_{number}",
            razorpay_payment_id=f"pay_{number}",
            number=number,
        )

    def _settle(self, order, gateway_id):
        refund = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="p1 pin",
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
            gateway_refund_id=gateway_id,
            request=request,
            source="test",
            on_settled=None,
        )

    def test_settle_dead_letter_alert_sends_only_after_commit(self):
        buyer = User.objects.create_user(
            "p194-buyer", "p194buyer@example.com", "S3cure-Passphrase!"
        )
        order = self._captured(buyer, "ORD-194-P1")
        payload = notifications.serialize_context(
            {"order": order, "refund_amount": f"100.00 {order.currency}"}
        )
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.REFUND_SETTLED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.REFUND_SETTLED, payload, "rfnd_P194"
            ),
            payload=payload,
            occurrence="rfnd_P194",
            attempts=4,
        )
        in_atomic_at_send = []

        def fake_send(*args, **kwargs):
            in_atomic_at_send.append(connection.in_atomic_block)

        with override_settings(ALERT_RECIPIENTS="ops@example.test"):
            with mock.patch.object(
                notifications, "send_email", side_effect=fake_send
            ) as send:
                with mock.patch.object(
                    notifications, "enqueue", side_effect=RuntimeError("outbox down")
                ):
                    with self.assertLogs("common.notifications", level="WARNING"):
                        receipt = self._settle(order, "rfnd_P194")
                self.assertEqual(receipt.refund.status, "processed")
                intent.refresh_from_db()
                self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
                self.assertEqual(intent.attempts, 5)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(in_atomic_at_send, [False])
                self.assertEqual(
                    notifications.replay_pending_notification_intents().examined, 0
                )
                self.assertEqual(send.call_count, 1)

    def test_dead_letter_alert_outside_transaction_sends_immediately(self):
        buyer = User.objects.create_user(
            "p194-out", "p194out@example.com", "S3cure-Passphrase!"
        )
        order = _order(buyer, number="ORD-194-OUT")
        payload = notifications.serialize_context({"order": order})
        intent = NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=notifications._dedup_key(
                AuditEvent.EventType.ORDER_SHIPPED, payload, None
            ),
            payload=payload,
            attempts=4,
        )
        in_atomic_at_send = []

        def fake_send(*args, **kwargs):
            in_atomic_at_send.append(connection.in_atomic_block)

        with override_settings(ALERT_RECIPIENTS="ops@example.test"):
            with mock.patch.object(
                notifications, "send_email", side_effect=fake_send
            ) as send:
                with mock.patch.object(
                    notifications, "enqueue", side_effect=RuntimeError("outbox down")
                ):
                    with self.assertLogs("common.notifications", level="WARNING"):
                        notifications.enqueue_durable(
                            AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
                        )
                self.assertEqual(send.call_count, 1)
                self.assertEqual(in_atomic_at_send, [False])
                intent.refresh_from_db()
                self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
                self.assertEqual(
                    notifications.replay_pending_notification_intents().examined, 0
                )
                self.assertEqual(send.call_count, 1)

    def test_intent_persist_failure_alert_is_queued_once_after_commit(self):
        # R3: the persist failure has no durable row, so the queued alert is
        # the only signal beside the ERROR log; it fires once, after the money
        # commits, never as inline SMTP inside the settlement transaction.
        from ops.tasks import send_notification_persist_failure_alert

        buyer = User.objects.create_user(
            "p194-persist", "p194persist@example.com", "S3cure-Passphrase!"
        )
        order = self._captured(buyer, "ORD-194-PERSIST")
        in_atomic_at_delay = []

        def fake_delay(*args, **kwargs):
            in_atomic_at_delay.append(connection.in_atomic_block)

        with mock.patch.object(
            NotificationIntent.objects,
            "get_or_create",
            side_effect=RuntimeError("db write refused"),
        ):
            with mock.patch.object(
                send_notification_persist_failure_alert,
                "delay",
                side_effect=fake_delay,
            ) as delay:
                with self.assertLogs("common.notifications", level="ERROR") as logs:
                    receipt = self._settle(order, "rfnd_P194_PERSIST")
        receipt.refund.refresh_from_db()
        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(delay.call_count, 1)
        self.assertEqual(in_atomic_at_delay, [False])
        self.assertEqual(
            delay.call_args.args,
            ("refund.settled", "RuntimeError: db write refused"),
        )
        self.assertRegex(
            "\n".join(logs.output),
            r"(?m)^ERROR:common\.notifications:notification intent could not "
            r"be persisted event=",
        )

    def test_intent_persist_failure_outside_transaction_queues_immediately(self):
        from ops.tasks import send_notification_persist_failure_alert

        in_atomic_at_delay = []

        def fake_delay(*args, **kwargs):
            in_atomic_at_delay.append(connection.in_atomic_block)

        with mock.patch.object(
            NotificationIntent.objects,
            "get_or_create",
            side_effect=RuntimeError("db write refused"),
        ):
            with mock.patch.object(
                send_notification_persist_failure_alert,
                "delay",
                side_effect=fake_delay,
            ) as delay:
                with self.assertLogs("common.notifications", level="ERROR"):
                    result = notifications.enqueue_durable(
                        AuditEvent.EventType.ORDER_SHIPPED, {}
                    )
        self.assertIsNone(result)
        self.assertEqual(delay.call_count, 1)
        self.assertEqual(in_atomic_at_delay, [False])

    def test_dead_letter_and_persist_failure_alerts_each_mail_once(self):
        # One shared cooldown bucket muted the second alert: a dead letter and
        # an intent-persist failure carry different triage information, so
        # each must produce its own mail without clearing the cache between.
        from ops.tasks import send_notification_persist_failure_alert

        with override_settings(ALERT_RECIPIENTS="ops@example.test"):
            with mock.patch.object(notifications, "send_email") as send:
                alerts.dead_letter_alert(1, "order.shipped", 5, "RuntimeError: boom")
                send_notification_persist_failure_alert(
                    "refund.settled", "RuntimeError: refused"
                )
        self.assertEqual(send.call_count, 2)
        details = [call.args[1]["detail"] for call in send.call_args_list]
        self.assertTrue(any("order.shipped" in text for text in details))
        self.assertTrue(any("refund.settled" in text for text in details))


@tag("notifications")
class ConcurrentReplayClaimTests(TransactionTestCase):
    # PR194-delta1 P3: concurrent sweeps claim each intent exactly once.
    reset_sequences = True

    def test_concurrent_sweeps_claim_each_intent_exactly_once(self):
        if not connection.features.has_select_for_update:
            self.skipTest("requires a row-locking engine (PG)")
        buyer = User.objects.create_user(
            "p194-claim", "p194claim@example.com", "S3cure-Passphrase!"
        )
        intents = []
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            for i in (1, 2):
                order = _order(buyer, number=f"ORD-194-CC{i}")
                intents.append(
                    notifications.enqueue_durable(
                        AuditEvent.EventType.ORDER_SHIPPED, {"order": order}
                    )
                )
        for intent in intents:
            intent.refresh_from_db()
            self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
            self.assertEqual(intent.attempts, 1)
        real_enqueue = notifications.enqueue
        # intent-claim-race: per-intent gates, 2s timeout. A double claim
        # releases its gate at once and names the row in the per-intent
        # count; a sole claimer proceeds after 2s, never a 15s stall.
        order_to_intent = {
            intent.payload["order"]["pk"]: intent.pk for intent in intents
        }
        calls = {intent.pk: 0 for intent in intents}
        calls_lock = threading.Lock()

        def run_sweeps(fake_enqueue):
            results, errors = [], []
            start = threading.Barrier(2)

            def worker():
                close_old_connections()
                try:
                    start.wait(timeout=15)
                    results.append(notifications.replay_pending_notification_intents())
                except Exception as exc:  # noqa: BLE001 - asserted below
                    errors.append(exc)
                finally:
                    close_old_connections()
                    connection.close()

            with mock.patch.object(notifications, "enqueue", side_effect=fake_enqueue):
                threads = [threading.Thread(target=worker) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(errors, [], f"sweep threads raised: {errors!r}")
            return results

        def make_fake(failing):
            gates = {intent.pk: threading.Barrier(2) for intent in intents}

            def fake_enqueue(*args, **kwargs):
                context = args[1] if len(args) > 1 else {}
                order_pk = (context.get("order") or {}).get("pk")
                intent_pk = order_to_intent.get(order_pk, ("unknown", order_pk))
                with calls_lock:
                    calls[intent_pk] = calls.get(intent_pk, 0) + 1
                    gate = gates.setdefault(intent_pk, threading.Barrier(2))
                with suppress(threading.BrokenBarrierError):
                    gate.wait(timeout=2)
                if failing:
                    raise RuntimeError("outbox down")
                return real_enqueue(*args, **kwargs)

            return fake_enqueue

        def assert_one_enqueue_per_intent(phase):
            expected = {intent.pk: 1 for intent in intents}
            self.assertEqual(
                calls,
                expected,
                f"{phase} phase enqueue calls per intent pk "
                f"(2 for a pk = double claim): {calls!r}",
            )
            self.assertEqual(sum(r for r in calls.values() if isinstance(r, int)), 2)

        # Failing sweeps: exactly one claim (attempts +1) and one enqueue per row.
        results = run_sweeps(make_fake(failing=True))
        assert_one_enqueue_per_intent("failing")
        self.assertEqual(sum(r.failed for r in results), 2)
        self.assertEqual(sum(r.delivered for r in results), 0)
        for intent in intents:
            intent.refresh_from_db()
            self.assertEqual(intent.status, NotificationIntent.Status.PENDING)
            self.assertEqual(
                intent.attempts,
                2,
                f"intent pk={intent.pk} attempts after failing phase",
            )
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        # Succeeding sweeps: one claim, one outbox row, DONE never overwritten.
        calls.update(dict.fromkeys(calls, 0))

        results = run_sweeps(make_fake(failing=False))
        assert_one_enqueue_per_intent("delivering")
        self.assertEqual(sum(r.delivered for r in results), 2)
        for intent in intents:
            intent.refresh_from_db()
            self.assertEqual(intent.status, NotificationIntent.Status.DONE)
            self.assertEqual(intent.attempts, 3)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="order.shipped").count(), 2
        )


@tag("notifications")
class IntentClaimRaceTests(TransactionTestCase):
    # intent-claim-race: one sweep owns a claim until its outcome stamp;
    # a snapshot read after that claim commits must not claim again.
    reset_sequences = True

    def _intent(self, key):
        return NotificationIntent.objects.create(
            event_type=AuditEvent.EventType.ORDER_SHIPPED,
            dedup_key=key,
            payload={},
        )

    def test_fresh_snapshot_after_claim_commit_cannot_claim_again(self):
        if not connection.features.has_select_for_update:
            self.skipTest("requires a row-locking engine (PG)")
        intent = self._intent("intent-claim-race-fresh")
        gate = threading.Barrier(2)
        results, errors = {}, []

        def worker(name, claim):
            close_old_connections()
            try:
                results[name] = claim()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                close_old_connections()
                connection.close()

        def claim_a():
            snap = NotificationIntent.objects.get(pk=intent.pk)
            claimed = notifications._claim_intent(snap)
            gate.wait(timeout=5)
            return claimed

        def claim_b():
            gate.wait(timeout=5)
            snap = NotificationIntent.objects.filter(
                pk=intent.pk, status=NotificationIntent.Status.PENDING
            ).first()
            return (
                notifications._claim_intent(snap)
                if snap is not None
                else "no-pending-row"
            )

        threads = [
            threading.Thread(target=worker, args=("a", claim_a)),
            threading.Thread(target=worker, args=("b", claim_b)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(t.is_alive() for t in threads), "claim threads stalled")
        self.assertEqual(errors, [])
        self.assertEqual(results.get("a"), 1)
        self.assertIsNone(
            results.get("b"),
            f"fresh post-claim snapshot re-claimed intent pk={intent.pk}: "
            f"attempts must stay 1, got claim={results.get('b')!r}",
        )
        intent.refresh_from_db()
        self.assertEqual(intent.attempts, 1)

    def test_same_object_cannot_claim_twice(self):
        intent = self._intent("intent-claim-race-same")
        snap = NotificationIntent.objects.get(pk=intent.pk)
        self.assertEqual(notifications._claim_intent(snap), 1)
        self.assertIsNone(
            notifications._claim_intent(snap),
            f"same snapshot claimed intent pk={intent.pk} twice",
        )
        intent.refresh_from_db()
        self.assertEqual(intent.attempts, 1)

    def test_expired_lease_allows_reclaim_after_crash(self):
        intent = self._intent("intent-claim-race-lease")
        snap = NotificationIntent.objects.get(pk=intent.pk)
        self.assertEqual(notifications._claim_intent(snap), 1)
        fresh = NotificationIntent.objects.get(pk=intent.pk)
        self.assertIsNone(
            notifications._claim_intent(fresh),
            f"intent pk={intent.pk} re-claimed while its claim lease is live",
        )
        later = timezone.now() + timedelta(hours=1)
        with mock.patch.object(notifications.timezone, "now", return_value=later):
            crashed = NotificationIntent.objects.get(pk=intent.pk)
            self.assertEqual(notifications._claim_intent(crashed), 2)
        intent.refresh_from_db()
        self.assertEqual(intent.attempts, 2)

    def test_failure_stamp_releases_claim_for_next_claim(self):
        intent = self._intent("intent-claim-race-release")
        snap = NotificationIntent.objects.get(pk=intent.pk)
        self.assertEqual(notifications._claim_intent(snap), 1)
        outcome = notifications._record_intent_failure_at(
            snap, RuntimeError("outbox down"), 1, 1
        )
        self.assertEqual(outcome, "failed")
        fresh = NotificationIntent.objects.get(pk=intent.pk)
        self.assertEqual(notifications._claim_intent(fresh), 2)
