"""Delete PaymentEvent rows past the --days retention window (#113)."""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from orders.models import PaymentEvent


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
        stale = PaymentEvent.objects.filter(created_at__lt=cutoff)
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
