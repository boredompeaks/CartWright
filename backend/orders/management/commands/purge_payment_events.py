"""Delete PaymentEvent rows past the --days retention window (#113)."""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from orders.models import PaymentEvent
from orders.replay import recorded_capture_events
from orders.state import WEBHOOK_REFUND_EVENTS


class Command(BaseCommand):
    help = "Delete payment events older than --days (required, no default)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            required=True,
            help="Retention window in days (see docs/retention.md).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be deleted without deleting it.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days < 0:
            raise CommandError("--days must be zero or greater.")

        cutoff = timezone.now() - timedelta(days=days)
        # RECORDED captures (replay queue) and unbound refunds are unfinished
        # work, not history: purging them would lose acknowledged money.
        pending = Q(pk__in=recorded_capture_events().values("pk")) | Q(
            event_type__in=WEBHOOK_REFUND_EVENTS,
            outcome=PaymentEvent.Outcome.RECORDED,
            order__isnull=True,
        )
        stale = PaymentEvent.objects.filter(created_at__lt=cutoff).exclude(pending)
        matched = stale.count()

        if options["dry_run"]:
            self.stdout.write(
                f"Dry run: {matched} payment event(s) older than "
                f"{days} day(s) would be deleted."
            )
            return

        stale.delete()
        self.stdout.write(
            f"Deleted {matched} payment event(s) older than {days} day(s)."
        )
