"""Replay durable notification intents into the outbox (issue #110 R2).

One bounded pass over PENDING NotificationIntent rows: each is enqueued
through the existing outbox path and marked DONE, or counts a failed attempt
toward the dead-letter bound (loud ops alert, never an infinite loop).
Scheduled by piggybacking the per-minute drain tick, which replays first.
"""

from django.core.management.base import BaseCommand

from common import notifications
from common.management.commands.drain_notification_outbox import positive_int


class Command(BaseCommand):
    help = (
        "Replay PENDING durable notification intents into the outbox: "
        "one bounded pass, idempotent (outbox dedup + DONE marking)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=positive_int, default=None)

    def handle(self, *args, **options):
        result = notifications.replay_pending_notification_intents(
            batch_size=options["batch_size"]
        )
        if options.get("verbosity", 1) >= 1:
            self.stdout.write(
                f"replay_notification_intents: examined {result.examined}; "
                f"delivered {result.delivered}, failed {result.failed}, "
                f"dead-lettered {result.dead}."
            )
