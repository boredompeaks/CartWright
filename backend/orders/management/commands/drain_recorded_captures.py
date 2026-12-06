"""Drain captures that a maintenance window deferred.

A signed capture delivered while the store was closed is already durable in
``PaymentEvent`` (outcome ``recorded``); the provider will not send it again
on demand. This command is the production drain: once maintenance is off it
replays those rows through the same idempotent handler the webhook uses, so
the order, stock and notification effects commit exactly once.
"""

from django.core.management.base import BaseCommand

from orders.maintenance import maintenance_active
from orders.models import PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED
from orders.webhooks import replay_recorded_event


class Command(BaseCommand):
    help = (
        "Replay payment.captured deliveries that were recorded while the "
        "store was in maintenance. No-op while maintenance is active; "
        "idempotent, so a repeated run never applies a capture twice."
    )

    def handle(self, *args, **options):
        # Maintenance is the deferral signal, not a failure: the beat keeps
        # ticking and the next tick after reopening drains the backlog.
        if maintenance_active():
            self.stdout.write(
                "drain_recorded_captures: maintenance is active; nothing replayed."
            )
            return

        examined = 0
        applied = 0
        recorded = PaymentEvent.objects.filter(
            outcome=PaymentEvent.Outcome.RECORDED,
            event_type=WEBHOOK_EVENT_CAPTURED,
        )
        for event in recorded:
            examined += 1
            if replay_recorded_event(event) == PaymentEvent.Outcome.APPLIED:
                applied += 1

        self.stdout.write(
            "drain_recorded_captures: "
            f"examined {examined} recorded capture(s); applied {applied}."
        )
