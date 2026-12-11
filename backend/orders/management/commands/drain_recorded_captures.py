"""Drain captures that a maintenance window deferred.

A signed capture delivered while the store was closed is already durable in
``PaymentEvent`` (outcome ``recorded``); the provider will not send it again
on demand. This command is the scheduled production drain: once maintenance
is off it replays those rows through the same idempotent handler the webhook
uses, so the order, stock and notification effects commit exactly once.
"""

from django.core.management.base import BaseCommand

from orders.replay import replay_recorded_captures


class Command(BaseCommand):
    help = (
        "Replay payment.captured deliveries that were recorded while the "
        "store was in maintenance. No-op while maintenance is active; "
        "idempotent, so a repeated run never applies a capture twice."
    )

    def handle(self, *args, **options):
        counts = replay_recorded_captures(respect_maintenance=True)
        if counts["maintenance"]:
            self.stdout.write(
                "drain_recorded_captures: maintenance is active; nothing replayed."
            )
            return

        self.stdout.write(
            "drain_recorded_captures: "
            f"examined {counts['examined']} recorded capture(s); "
            f"applied {counts['applied']}; failed {counts['failed']}."
        )
