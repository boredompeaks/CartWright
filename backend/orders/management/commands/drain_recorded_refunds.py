"""Drain refund deliveries that were recorded but never booked.

A refund webhook that arrives before its payment is bound cannot find the
order, so it is recorded bare and its post-commit reconcile is the only
attempt to book it. A lock timeout there would acknowledge the delivery with
no ledger row and no retry (Devin #299). This command is the durable retry:
each recorded refund delivery is reconciled against its now-bound order,
idempotently, until the local balance matches what the provider returned.
"""

from django.core.management.base import BaseCommand

from orders.replay import replay_recorded_refunds


class Command(BaseCommand):
    help = (
        "Book recorded refund webhook deliveries whose payment is now bound. "
        "Idempotent, so a repeated run never books a refund twice."
    )

    def handle(self, *args, **options):
        counts = replay_recorded_refunds()
        self.stdout.write(
            "drain_recorded_refunds: "
            f"examined {counts['examined']} recorded refund(s); "
            f"booked {counts['booked']}; unbound {counts['unbound']}; "
            f"failed {counts['failed']}."
        )
