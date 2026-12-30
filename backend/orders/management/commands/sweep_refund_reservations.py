"""``manage.py sweep_refund_reservations [--dry-run]``.

Settles PENDING refund reservations whose ``reserved_until`` has lapsed. The
refund writer leaves such a row behind when the process dies after committing
the reservation but before the gateway outcome is applied; the row already
stops reducing the order's balance once it lapses, but without this command
nothing ever records WHY it stopped reserving.

The failure code is decided by durable attempt evidence:

* ``gateway_attempted_at`` is NULL - no provider request was committed, so the
  row is FAILED ``reservation_expired`` exactly as before, and the existing
  verified-reopen path may retry it;
* ``gateway_attempted_at`` is set - a request MAY have moved money and no
  gateway id is bound, so the row is FAILED ``reconcile_required``. That row
  blocks every new reservation for the order until
  ``reconcile_refund_attempts`` resolves it against the provider.

The sweep is deliberately visible, never a silent release:

* only rows with a NON-NULL, lapsed ``reserved_until`` are selected - a NULL
  expiry means "held indefinitely by design" and is never touched;
* each row is re-read under a row lock and re-checked under
  ``status=PENDING`` in its own atomic update, so a row that settled
  concurrently is left alone (and not counted), and the attempt-evidence read
  cannot race the writer's marker commit;
* every swept row is logged with the reason code and printed with its order
  and amount, and the summary line reports the count;
* staff are mailed the rows this run made ``reconcile_required``. A row is
  swept once, so later runs do not repeat it.

``--dry-run`` reports the same candidates and changes nothing. Any unexpected
error exits 1 through ``CommandError`` rather than looking like a clean sweep.
"""

import logging

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ops.alerts import notify_refund_outcome_unknown
from orders.models import Refund
from orders.refunds import transition_refund

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Settle PENDING refund reservations whose reserved_until has lapsed. "
        "Rows with gateway attempt evidence become FAILED reconcile_required; "
        "unattempted rows keep reservation_expired. --dry-run reports without "
        "changing anything; NULL reserved_until rows are never swept."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report the expired reservations without changing any row.",
        )

    def handle(self, *args, **options):
        try:
            self._sweep(dry_run=options["dry_run"])
        except Exception as exc:
            logger.exception("Refund reservation sweep failed: %s", exc)
            raise CommandError(f"refund reservation sweep failed: {exc}") from exc

    def _sweep(self, *, dry_run):
        now = timezone.now()
        candidates = list(
            Refund.objects.filter(
                status=Refund.Status.PENDING,
                reserved_until__isnull=False,
                reserved_until__lte=now,
            )
            .order_by("pk")
            .values_list("pk", "order_id", "amount", "gateway_attempted_at")
        )

        swept = 0
        unknown = []
        try:
            for candidate in candidates:
                failure_code = self._settle_lapsed(candidate, now=now, dry_run=dry_run)
                if failure_code is None:
                    continue
                swept += 1
                if failure_code == Refund.FailureCode.RECONCILE_REQUIRED:
                    unknown.append(candidate[:3])
        finally:
            # Rows already committed are never selected again, so tell staff
            # about them even when a later row fails.
            notify_refund_outcome_unknown(unknown)

        if dry_run:
            self.stdout.write(
                f"swept 0 expired refund reservation(s) "
                f"(dry run; {len(candidates)} would be swept)"
            )
        else:
            self.stdout.write(
                f"swept {swept} expired refund reservation(s) "
                f"({len(unknown)} reconcile_required)"
            )

    def _settle_lapsed(self, candidate, *, now, dry_run):
        """Fail one lapsed row; its failure code, or None if left alone."""
        refund_pk, order_id, amount, gateway_attempted_at = candidate
        failure_code = (
            Refund.FailureCode.RECONCILE_REQUIRED
            if gateway_attempted_at is not None
            else Refund.FailureCode.RESERVATION_EXPIRED
        )
        if dry_run:
            self.stdout.write(
                f"would sweep refund {refund_pk} "
                f"(order {order_id}, amount {amount}, {failure_code})"
            )
            return None

        with transaction.atomic():
            row = Refund.objects.select_for_update().filter(pk=refund_pk).first()
            if (
                row is None
                or row.status != Refund.Status.PENDING
                or row.reserved_until is None
                or row.reserved_until > now
            ):
                updated = 0
            else:
                # Re-decide under the lock: the writer commits the attempt
                # marker with a conditional UPDATE, so either it sees this
                # row still PENDING or this sweep sees the marker.
                failure_code = (
                    Refund.FailureCode.RECONCILE_REQUIRED
                    if row.gateway_attempted_at is not None
                    else Refund.FailureCode.RESERVATION_EXPIRED
                )
                updated = transition_refund(
                    row,
                    Refund.Status.FAILED,
                    expected_from=Refund.Status.PENDING,
                    attestation="sweep",
                    failure_code=failure_code,
                    reserved_until=None,
                    claim_token=None,  # task: PR193-delta2 release any worker claim
                    updated_at=now,
                )
        if updated != 1:
            # A concurrent settlement/retry won the row; it is not an
            # expired reservation any more, so nothing is released and
            # nothing is counted.
            logger.info(
                "Refund reservation %s was no longer PENDING; left alone.",
                refund_pk,
            )
            return None

        logger.warning(
            "Swept expired refund reservation %s (order %s, amount %s): "
            "failure_code=%s.",
            refund_pk,
            order_id,
            amount,
            failure_code,
        )
        self.stdout.write(
            f"swept refund {refund_pk} (order {order_id}, amount {amount}, "
            f"{failure_code})"
        )
        return failure_code
