"""Replay signed captures recorded while the store was in maintenance.

The operator's manual reopening step. It is a thin wrapper over
``orders.replay.replay_recorded_captures`` -- the same core the scheduled
``drain_recorded_captures`` command uses -- so the manual and automatic paths
cannot diverge. Safe to re-run; already-applied or refused rows are skipped.
"""

from django.core.management.base import BaseCommand

from orders.replay import recorded_capture_events, replay_recorded_captures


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
        if options["dry_run"]:
            event_ids = list(
                recorded_capture_events().values_list("event_id", flat=True)
            )
            self.stdout.write(
                f"{len(event_ids)} recorded capture(s) would be replayed: "
                f"{', '.join(event_ids) or '(none)'}"
            )
            return

        counts = replay_recorded_captures(respect_maintenance=False)
        self.stdout.write(
            "replay_maintenance_captures: "
            f"applied={counts['applied']} "
            f"still_recorded={counts['recorded']} "
            f"refused={counts['refused']}"
        )
