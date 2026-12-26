"""Delete PaymentEvent rows past the --days retention window (#113)."""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef
from django.utils import timezone

from orders.models import Order, PaymentEvent
from orders.replay import recorded_capture_events
from orders.state import STRANDED_PAYMENT_STATUSES, WEBHOOK_REFUND_EVENTS
from orders.webhooks import _bindable_refund, _entity, _store_money


def _reconcilable_unbound_refund(event):
    # Same inputs _reconcile_recorded_refunds needs: payment ref, refund id,
    # and an amount (stored column, else the payload's).
    entity = _entity(event.payload, "refund")
    amount = event.amount
    if amount is None:
        amount = _store_money(entity.get("amount"))
    return _bindable_refund(
        event.gateway_payment_id, str(entity.get("id") or ""), amount
    )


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
        # RECORDED captures (queued, or waiting for the healer) and reconcilable unbound refunds
        # are unfinished work; incomplete notices past the window expire.
        unbound_refunds = PaymentEvent.objects.filter(
            created_at__lt=cutoff,
            event_type__in=WEBHOOK_REFUND_EVENTS,
            outcome=PaymentEvent.Outcome.RECORDED,
            order__isnull=True,
        ).only("pk", "gateway_payment_id", "amount", "payload", "created_at")
        unpaid = Order.objects.filter(
            razorpay_order_id=OuterRef("claimed_order_id"),
            payment_status__in=STRANDED_PAYMENT_STATUSES,
        )
        waiting = PaymentEvent.waiting_captures().filter(Exists(unpaid))
        pending = (
            recorded_capture_events()
            .values("pk")
            .union(
                PaymentEvent.objects.filter(
                    pk__in=[
                        event.pk
                        for event in unbound_refunds
                        if _reconcilable_unbound_refund(event)
                    ]
                ).values("pk"),
                waiting.order_by().values("pk"),
            )
        )
        stale = PaymentEvent.objects.filter(created_at__lt=cutoff).exclude(
            pk__in=pending
        )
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
