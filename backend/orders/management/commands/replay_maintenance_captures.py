"""Replay signed captures recorded while the store was in maintenance.

This is the operator's reopening step, deliberately manual: the PaymentEvent
row is already the durable queue, and ``replay_recorded_event`` applies it
through the same idempotent handler the webhook uses. Safe to re-run; only
RECORDED capture events are candidates, and applied or refused rows are left
alone. Automatic scheduling belongs to reconciliation (#86).
"""

from django.core.management.base import BaseCommand

from orders.models import PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED
from orders.webhooks import replay_recorded_event


class Command(BaseCommand):
    help = (
        "Apply captured payment webhooks recorded while maintenance was on. "
        "Run after clearing maintenance; safe to repeat. Use --dry-run to "
        "list the event ids without writing."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List the recorded captures that would be replayed, no writes.",
        )

    def handle(self, *args, **options):
        events = PaymentEvent.objects.filter(
            event_type=WEBHOOK_EVENT_CAPTURED,
            outcome=PaymentEvent.Outcome.RECORDED,
        ).order_by("id")

        if options["dry_run"]:
            event_ids = list(events.values_list("event_id", flat=True))
            self.stdout.write(
                f"{len(event_ids)} recorded capture(s) would be replayed: "
                f"{', '.join(event_ids) or '(none)'}"
            )
            return

        counts = {
            PaymentEvent.Outcome.APPLIED: 0,
            PaymentEvent.Outcome.RECORDED: 0,
            PaymentEvent.Outcome.REFUSED: 0,
        }
        for event in events:
            counts[replay_recorded_event(event)] += 1

        self.stdout.write(
            "replay_maintenance_captures: "
            f"applied={counts[PaymentEvent.Outcome.APPLIED]} "
            f"still_recorded={counts[PaymentEvent.Outcome.RECORDED]} "
            f"refused={counts[PaymentEvent.Outcome.REFUSED]}"
        )
