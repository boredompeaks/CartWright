"""Bounded PaymentEvent purge (#113): only rows past --days are deleted."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from orders.models import Order, PaymentEvent


class PurgePaymentEventsTests(TestCase):
    def _event(
        self,
        event_id,
        age,
        *,
        event_type="payment.captured",
        outcome=None,
        payload=None,
        gateway_payment_id="",
    ):
        event = PaymentEvent.objects.create(
            event_id=event_id,
            event_type=event_type,
            payload=payload or {},
            gateway_payment_id=gateway_payment_id,
            outcome=outcome or PaymentEvent.Outcome.APPLIED,
        )
        PaymentEvent.objects.filter(pk=event.pk).update(created_at=timezone.now() - age)
        return event

    def _refund(self, event_id, age, *, amount=5000):
        entity = {"id": "rfnd_PURGE1", "payment_id": "pay_PURGE1"}
        if amount is not None:
            entity["amount"] = amount
        return self._event(
            event_id,
            age,
            event_type="refund.processed",
            outcome=PaymentEvent.Outcome.RECORDED,
            payload={
                "event": "refund.processed",
                "payload": {"refund": {"entity": entity}},
            },
            gateway_payment_id="pay_PURGE1",
        )

    def test_purge_deletes_only_rows_past_retention(self):
        self.assertIn("purge_payment_events", get_commands())
        old = self._event("evt_PURGE_OLD", timedelta(days=31))
        fresh = self._event("evt_PURGE_FRESH", timedelta(days=10))

        out = StringIO()
        call_command("purge_payment_events", days=30, stdout=out)

        self.assertIn(
            "Deleted 1 payment event(s) older than 30 day(s).", out.getvalue()
        )
        self.assertFalse(PaymentEvent.objects.filter(pk=old.pk).exists())
        self.assertTrue(PaymentEvent.objects.filter(pk=fresh.pk).exists())

    def test_purge_dry_run_deletes_nothing(self):
        self.assertIn("purge_payment_events", get_commands())
        old = self._event("evt_PURGE_DRY", timedelta(days=31))

        out = StringIO()
        call_command("purge_payment_events", days=30, dry_run=True, stdout=out)

        self.assertIn("would be deleted", out.getvalue())
        self.assertTrue(PaymentEvent.objects.filter(pk=old.pk).exists())

    def test_purge_keeps_unfinished_recorded_work(self):
        self.assertIn("purge_payment_events", get_commands())
        # A maintenance-deferred capture is the replay queue, and a complete
        # unbound refund awaits binding: neither is history the purge may drop.
        capture = self._event(
            "evt_PURGE_PENDING1",
            timedelta(days=31),
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        # A deferred capture is linked to its order.
        order = Order.objects.create(
            user=User.objects.create_user("purge"), total_amount=10
        )
        PaymentEvent.objects.filter(pk=capture.pk).update(order=order)
        refund = self._refund("evt_PURGE_PENDING2", timedelta(days=31))
        incomplete = self._refund("evt_PURGE_PENDING3", timedelta(days=31), amount=None)

        call_command("purge_payment_events", days=30, stdout=StringIO())

        self.assertTrue(PaymentEvent.objects.filter(pk=capture.pk).exists())
        self.assertTrue(PaymentEvent.objects.filter(pk=refund.pk).exists())
        self.assertFalse(PaymentEvent.objects.filter(pk=incomplete.pk).exists())

    def test_purge_expires_incomplete_unbound_refunds_only_past_retention(self):
        self.assertIn("purge_payment_events", get_commands())
        old = self._refund("evt_PURGE_INCOMPLETE", timedelta(days=31), amount=None)
        fresh = self._refund("evt_PURGE_INCOMPLETE2", timedelta(days=10), amount=None)

        call_command("purge_payment_events", days=30, stdout=StringIO())

        self.assertFalse(PaymentEvent.objects.filter(pk=old.pk).exists())
        self.assertTrue(PaymentEvent.objects.filter(pk=fresh.pk).exists())

    def test_purge_refuses_a_negative_window(self):
        self.assertIn("purge_payment_events", get_commands())
        with self.assertRaises(CommandError):
            call_command("purge_payment_events", days=-1, stdout=StringIO())
