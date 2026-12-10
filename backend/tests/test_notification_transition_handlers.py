"""Issue #110: transitions enqueued from orders/events.py have handlers
producing one outbox row; handler-less events warn, never silently no-op."""

import ast
import logging
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core import mail
from django.test import tag

from common import notifications
from common.models import AuditEvent, NotificationOutbox
from common.testing import ApiTestCase
from orders.events import TRANSITION_EVENTS, notify_transition
from orders.models import Order


def _make_order(user, total="499.99"):
    return Order.objects.create(
        user=user,
        full_name="Transition Buyer",
        phone="9876543210",
        address="12 Rose Lane",
        city="Mumbai",
        state="Maharashtra",
        pincode="400001",
        total_amount=Decimal(total),
    )


def _enumerated_transition_events():
    """Enumerate TRANSITION_EVENTS members from the file's AST, so a new
    transition without a handler fails the coverage test."""
    source = (
        Path(__file__).resolve().parent.parent / "orders" / "events.py"
    ).read_text()
    tree = ast.parse(source)
    names = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "TRANSITION_EVENTS"
            for t in node.targets
        ):
            continue
        for value in node.value.values:  # type: ignore[attr-defined]
            # AuditEvent.EventType.<NAME>
            names.append(value.attr)
    return [AuditEvent.EventType[name] for name in names]


@tag("notifications")
class TransitionHandlerCoverageTests(ApiTestCase):
    def test_registry_covers_every_event_enqueued_from_orders_events(self):
        enumerated = _enumerated_transition_events()
        # The mechanical enumeration must agree with the imported contract.
        self.assertEqual(set(enumerated), set(TRANSITION_EVENTS.values()))
        self.assertGreater(len(enumerated), 0)
        for event_type in enumerated:
            with self.subTest(event_type=event_type):
                self.assertIsNotNone(notifications._EVENT_HANDLERS.get(event_type))
                self.assertNotIn(event_type, notifications.events_without_handler())

    def test_each_transition_produces_one_outbox_row_delivered_by_worker(self):
        keywords = {
            "shipped": "shipped",
            "delivered": "delivered",
            "cancelled": "cancelled",
        }
        subjects = {
            "shipped": "Your Cartwright order #{oid} has shipped",
            "delivered": "Your Cartwright order #{oid} has been delivered",
            "cancelled": "Your Cartwright order #{oid} was cancelled",
        }
        for transition, event_type in TRANSITION_EVENTS.items():
            with self.subTest(transition=transition):
                mail.outbox.clear()
                order = _make_order(self.make_user(f"buyer{transition}"))
                row = notifications.enqueue(event_type, {"order": order})
                self.assertIsNotNone(row, f"no outbox row for {event_type}")
                self.assertEqual(
                    NotificationOutbox.objects.filter(
                        event_type=str(event_type)
                    ).count(),
                    1,
                )
                result = notifications.drain_notifications()
                self.assertEqual(result.sent, 1)
                self.assertEqual(len(mail.outbox), 1)
                message = mail.outbox[0]
                self.assertEqual(message.to, [order.user.email])
                self.assertEqual(
                    message.subject, subjects[transition].format(oid=order.id)
                )
                self.assertIn(keywords[transition], message.subject.lower())
                self.assertIn(f"Order number: #{order.id}", message.body)
                self.assertIn(f"{settings.FRONTEND_URL}/orders/", message.body)
                row.refresh_from_db()
                self.assertEqual(row.status, NotificationOutbox.Status.SENT)

    def test_notify_transition_end_to_end_writes_a_row_per_transition(self):
        for transition, event_type in TRANSITION_EVENTS.items():
            with self.subTest(transition=transition):
                order = _make_order(self.make_user(f"e2e{transition}"))
                notify_transition(order, "confirmed", transition)
                self.assertTrue(
                    NotificationOutbox.objects.filter(
                        event_type=str(event_type),
                        payload__order__pk=order.pk,
                    ).exists()
                )

    def test_guest_order_transition_mails_the_guest_address(self):
        # Blind probe: handlers must use order.recipient (guest_email for
        # guests), exactly like ORDER_PAID, not order.user.email.
        order = Order.objects.create(
            full_name="Guest Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("499.99"),
            guest_email="guestbuyer@example.com",
            guest_token="guest-token-110",
        )
        row = notifications.enqueue(
            AuditEvent.EventType.ORDER_DELIVERED, {"order": order}
        )
        self.assertIsNotNone(row)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(mail.outbox[-1].to, ["guestbuyer@example.com"])

    def test_missing_order_context_warns_with_the_event_label(self):
        for transition, event_type in TRANSITION_EVENTS.items():
            with self.subTest(transition=transition):
                with self.assertLogs("common.notifications", level="WARNING") as logs:
                    notifications.dispatch(event_type, {})
                self.assertIn(
                    f":dispatch {event_type}: missing order in context",
                    "\n".join(logs.output),
                )
                self.assertEqual(len(mail.outbox), 0)

    def test_duplicate_enqueue_does_not_double_send(self):
        order = _make_order(self.make_user("dupbuyer"))
        event_type = AuditEvent.EventType.ORDER_SHIPPED
        first = notifications.enqueue(event_type, {"order": order})
        second = notifications.enqueue(event_type, {"order": order})
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)


@tag("notifications")
class HandlerLessWarningTests(ApiTestCase):
    def test_known_event_without_handler_dispatch_warns(self):
        # ORDER_CREATED is a vocabulary member with no customer handler.
        with self.assertLogs("common.notifications", level="WARNING") as logs:
            notifications.dispatch(AuditEvent.EventType.ORDER_CREATED, {})
        self.assertTrue(
            any(r.levelno >= logging.WARNING for r in logs.records), logs.records
        )
        self.assertIn("no notification registered", "\n".join(logs.output))
        self.assertEqual(len(mail.outbox), 0)

    def test_known_event_without_handler_enqueue_warns_and_writes_no_row(self):
        with self.assertLogs("common.notifications", level="WARNING") as logs:
            result = notifications.enqueue(
                AuditEvent.EventType.ORDER_CREATED, {"order": None}
            )
        self.assertIsNone(result)
        self.assertTrue(
            any(r.levelno >= logging.WARNING for r in logs.records), logs.records
        )
        self.assertEqual(NotificationOutbox.objects.count(), 0)

    def test_unknown_event_enqueue_warns_and_writes_no_row(self):
        with self.assertLogs("common.notifications", level="WARNING") as logs:
            result = notifications.enqueue("order.teleported", {"order": None})
        self.assertIsNone(result)
        self.assertTrue(
            any(r.levelno >= logging.WARNING for r in logs.records), logs.records
        )
        self.assertEqual(NotificationOutbox.objects.count(), 0)
