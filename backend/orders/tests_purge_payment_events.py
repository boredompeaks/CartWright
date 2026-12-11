"""Bounded PaymentEvent purge (#113): only rows past --days are deleted."""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from orders.models import PaymentEvent


class PurgePaymentEventsTests(TestCase):
    def _event(self, event_id, age):
        event = PaymentEvent.objects.create(
            event_id=event_id,
            event_type="payment.captured",
            payload={},
        )
        PaymentEvent.objects.filter(pk=event.pk).update(created_at=timezone.now() - age)
        return event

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

    def test_purge_refuses_a_negative_window(self):
        self.assertIn("purge_payment_events", get_commands())
        with self.assertRaises(CommandError):
            call_command("purge_payment_events", days=-1, stdout=StringIO())
