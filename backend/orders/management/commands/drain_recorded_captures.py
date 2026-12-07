"""Drain captures that a maintenance window deferred.

A signed capture delivered while the store was closed is already durable in
``PaymentEvent`` (outcome ``recorded``); the provider will not send it again
on demand. This command is the production drain: once maintenance is off it
replays those rows through the same idempotent handler the webhook uses, so
the order, stock and notification effects commit exactly once.
"""

import logging

from django.core.management.base import BaseCommand

from orders.maintenance import maintenance_active
from orders.models import PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED
from orders.webhooks import replay_recorded_event

logger = logging.getLogger(__name__)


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
        failed = 0
        recorded = PaymentEvent.objects.filter(
            outcome=PaymentEvent.Outcome.RECORDED,
            event_type=WEBHOOK_EVENT_CAPTURED,
        )
        for event in recorded:
            examined += 1
            try:
                outcome = replay_recorded_event(event)
            except Exception:
                # One malformed row must not strand every later capture: log
                # it and keep draining; the row stays RECORDED for the next
                # pass and for an operator to inspect.
                failed += 1
                logger.exception(
                    "drain_recorded_captures: replay failed for event %s; continuing",
                    event.event_id,
                )
                continue
            if outcome == PaymentEvent.Outcome.APPLIED:
                applied += 1

        self.stdout.write(
            "drain_recorded_captures: "
            f"examined {examined} recorded capture(s); applied {applied}; "
            f"failed {failed}."
        )
