"""Scheduled deletion of spent notification rows, the named deletion owner for ``NotificationOutbox`` and terminal ``NotificationIntent`` rows.

The outbox payload deliberately keeps unscrubbed one-time token material, so every row past ``expires_at`` is deleted; rows inside their window are never touched. A terminal intent's payload is scrubbed, but its ``dedup_key`` still embeds the payload, so terminal intents past the same TTL from creation are deleted too (PR225-delta2).
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from common.idempotency import expired_records
from common.models import (
    NOTIFICATION_OUTBOX_DEFAULT_TTL_SECONDS,
    NotificationIntent,
    NotificationOutbox,
)
from ops import alerts

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Delete notification-outbox rows whose expires_at has passed, which is "
        "the compensating control for the outbox payload not being scrubbed "
        "of one-time token material, plus DONE/DEAD intents older than the "
        "same TTL (their dedup_key still embeds the payload). Rows inside "
        "their window are never touched: a pending row there is a "
        "notification still owed. Also deletes idempotency records past "
        "their retention. Idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="report how many rows would be deleted, and delete none.",
        )
        parser.add_argument(
            "--grace-seconds",
            type=int,
            default=0,
            help=(
                "how much LONGER than the configured bound to keep an expired "
                "row. The cutoff is moved back by this many seconds, so 3600 "
                "deletes a row one hour after it expired rather than at the "
                "instant it did. Clamped at zero: a negative value cannot "
                "move the cutoff forward and delete a row that has not "
                "expired."
            ),
        )

    def handle(self, *args, **options):
        # No return value: call_command treats a non-None handle() result as
        # output text, and the count is the stdout summary.
        grace = max(0, options.get("grace_seconds") or 0)
        cutoff = timezone.now() - timedelta(seconds=grace)
        spent = NotificationOutbox.objects.filter(expires_at__lte=cutoff)
        # PR225-delta2: terminal intents only (PENDING is still owed), aged
        # from creation by the same TTL that bounds the outbox row.
        ttl_seconds = max(
            0,
            int(
                getattr(
                    settings,
                    "NOTIFICATION_OUTBOX_TTL_SECONDS",
                    NOTIFICATION_OUTBOX_DEFAULT_TTL_SECONDS,
                )
            ),
        )
        intent_cutoff = cutoff - timedelta(seconds=ttl_seconds)
        spent_intents = NotificationIntent.objects.filter(
            created_at__lte=intent_cutoff,
            status__in=[
                NotificationIntent.Status.DONE,
                NotificationIntent.Status.DEAD,
            ],
        )
        stale_records = expired_records()
        if options.get("dry_run"):
            record_doomed = stale_records.count()
            doomed = spent.count()
            intent_doomed = spent_intents.count()
        else:
            # Rows past expiry that never reached a terminal delivery state are
            # deleted here without ever being marked DEAD. Log the exact count
            # and concrete ids BEFORE the delete: a crash between the delete and
            # any later summary would otherwise leave no evidence at all
            # (#110 R4 alert half). The two deletes share one transaction so a
            # mid-way failure cannot leave a half-purged queue.
            undelivered = spent.filter(
                status__in=(
                    NotificationOutbox.Status.PENDING,
                    NotificationOutbox.Status.FAILED,
                )
            )
            undelivered_count = undelivered.count()
            undelivered_lines = [
                f"- outbox pk={row['pk']} {row['event_type']} "
                f"status={row['status']} "
                f"expires_at={row['expires_at']:%Y-%m-%d %H:%M:%S}"
                for row in undelivered.order_by("expires_at", "pk").values(
                    "pk", "event_type", "status", "expires_at"
                )[: alerts.NOTIFICATION_BACKLOG_LINE_LIMIT]
            ]
            if undelivered_count:
                logger.error(
                    "purge_notification_outbox: deleting %d expired undelivered "
                    "notification outbox row(s) at or before %s (first %d listed): "
                    "%s",
                    undelivered_count,
                    cutoff.isoformat(),
                    len(undelivered_lines),
                    "; ".join(line.removeprefix("- ") for line in undelivered_lines),
                )
            with transaction.atomic():
                doomed, _ = spent.delete()
                intent_doomed, _ = spent_intents.delete()
            record_doomed, _ = stale_records.delete()
            if undelivered_count:
                alerts.notify_notification_backlog(
                    purged_undelivered=undelivered_count,
                    purged_lines=undelivered_lines,
                    cooldown_key=f"{alerts.NOTIFICATION_BACKLOG}:purge",
                )
        if options.get("verbosity", 1) >= 1:
            verb = "would delete" if options.get("dry_run") else "deleted"
            self.stdout.write(
                f"purge_notification_outbox: {verb} {doomed} expired "
                f"notification outbox row(s) at or before {cutoff.isoformat()} "
                f"and {intent_doomed} terminal notification intent(s) created "
                f"at or before {intent_cutoff.isoformat()}."
                f" Also {verb} {record_doomed} expired idempotency record(s)."
            )
