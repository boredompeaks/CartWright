"""``manage.py reconcile_refund_attempts [--order ID] [--dry-run]``.

Resolve FAILED ``reconcile_required`` refund rows against the provider. Such a
row means: a gateway request may have moved money, no gateway id is bound, and
the refund admission gate is blocking the order until this command answers.
It never guesses from local state - the provider listing is the oracle:

* exactly one refund for the payment matches the row's amount and currency,
  is ``processed`` and unbound: bind its id and settle the row PROCESSED
  through the normal settlement path (payment dimension, audit, event);
* no matching refund exists: after a grace window longer than the provider
  socket timeout, the attempt provably moved nothing, so the row is re-armed
  as a fresh reservation and may settle or lapse normally (the attempt marker
  is kept: a second lapse re-enters reconciliation instead of silently
  freeing the money);
* several matches, a non-processed match, a bound gateway id or an unreadable
  listing: report it and change nothing. Ambiguity keeps the gate closed.

The command refuses to run when the configured adapter cannot list refunds for
a payment: an empty answer from an adapter that cannot answer is not proof.
``--dry-run`` prints the same decisions without writing.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from common.models import AuditEvent
from common.money import quantize_money, to_minor_units
from orders.models import Order, Refund
from orders.provider import (
    ProviderUnavailable,
    get_provider_adapter,
    list_refunds_for_payment,
)
from orders.refunds import (
    RESERVATION_TTL,
    _ExpiredRowChanged,
    _recover_and_settle,
    _transition_refund,
)

logger = logging.getLogger(__name__)

SOURCE = "RECONCILE"
# A listing that runs while the gateway request is still in flight proves
# nothing. The socket timeout bounds one request; the margin covers the
# response/connection tail before absence is trusted.
ABSENCE_GRACE = timedelta(seconds=settings.RAZORPAY_TIMEOUT + 60)


class Command(BaseCommand):
    help = (
        "Reconcile refund attempts whose gateway outcome is unknown against "
        "the provider: adopt a unique processed match, re-arm on verified "
        "absence, report ambiguity without changing anything. --dry-run "
        "prints the decisions."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--order",
            type=int,
            default=None,
            help="Only reconcile this order id.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be adopted/re-armed without writing.",
        )

    def handle(self, *args, **options):
        try:
            self._reconcile(order_id=options["order"], dry_run=options["dry_run"])
        except CommandError:
            raise
        except Exception as exc:
            logger.exception("Refund attempt reconciliation failed: %s", exc)
            raise CommandError(f"refund attempt reconciliation failed: {exc}") from exc

    def _reconcile(self, *, order_id, dry_run):
        now = timezone.now()
        rows = Refund.objects.filter(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
        ).select_related("order")
        if order_id is not None:
            rows = rows.filter(order_id=order_id)
        rows = list(rows.order_by("pk"))

        unswept = Refund.objects.filter(
            status=Refund.Status.PENDING,
            gateway_attempted_at__isnull=False,
            reserved_until__lte=now,
        )
        if order_id is not None:
            unswept = unswept.filter(order_id=order_id)
        for refund_pk in unswept.values_list("pk", flat=True):
            self.stderr.write(
                f"refund {refund_pk} is a lapsed attempted reservation; run "
                "sweep_refund_reservations first so it becomes "
                "reconcile_required"
            )

        if not rows:
            self.stdout.write("no refund attempts require reconciliation")
            return

        adapter = get_provider_adapter()
        adopted = 0
        rearmed = 0
        for row in rows:
            outcome = self._resolve(row, adapter, now=now, dry_run=dry_run)
            if outcome == "adopted":
                adopted += 1
            elif outcome == "rearmed":
                rearmed += 1
        self.stdout.write(
            f"reconciled {len(rows)} refund attempt(s): adopted {adopted}, "
            f"re-armed {rearmed}"
        )

    def _resolve(self, row, adapter, *, now, dry_run):
        order = row.order
        payment_id = order.razorpay_payment_id
        label = f"refund {row.pk} (order {order.pk}, {row.amount} {order.currency})"
        if not payment_id:
            self.stdout.write(f"{label}: no gateway payment; operator review")
            return "ambiguous"

        try:
            records = list_refunds_for_payment(adapter, payment_id)
        except ProviderUnavailable as exc:
            raise CommandError(
                f"gateway refund listing failed for {label}: {exc}"
            ) from exc

        bound = set(
            Refund.objects.exclude(pk=row.pk)
            .exclude(gateway_refund_id__isnull=True)
            .exclude(gateway_refund_id="")
            .values_list("gateway_refund_id", flat=True)
        )
        try:
            expected_minor = to_minor_units(quantize_money(row.amount), order.currency)
        except Exception as exc:
            self.stdout.write(f"{label}: amount has no minor unit ({exc})")
            return "ambiguous"

        candidates = []
        bound_match = None
        for record in records:
            if not record.id:
                continue
            if record.payment_id and record.payment_id != payment_id:
                continue
            if isinstance(record.amount_minor, bool) or not isinstance(
                record.amount_minor, int
            ):
                continue
            if record.amount_minor != expected_minor:
                continue
            if str(record.currency or "").upper() != str(order.currency).upper():
                continue
            if record.id in bound:
                # The same money is already represented by another row:
                # adopting it here would double-count, and calling the
                # attempt absent would be a lie. Operator decides.
                bound_match = record
                continue
            candidates.append(record)

        if bound_match is not None:
            self.stdout.write(
                f"{label}: matching gateway refund {bound_match.id} is "
                "already bound to another refund row; operator review"
            )
            return "ambiguous"
        if len(candidates) > 1:
            ids = ", ".join(str(record.id) for record in candidates)
            self.stdout.write(
                f"{label}: {len(candidates)} gateway refunds match ({ids}); "
                "operator review"
            )
            return "ambiguous"
        if len(candidates) == 1:
            record = candidates[0]
            if record.status != "processed":
                self.stdout.write(
                    f"{label}: gateway refund {record.id} is "
                    f"{record.status!r}, not processed; operator review"
                )
                return "ambiguous"
            if dry_run:
                self.stdout.write(f"{label}: would adopt gateway refund {record.id}")
                return "adopted"
            try:
                receipt = _recover_and_settle(
                    expired=row,
                    order=order,
                    echo_pk=None,
                    gateway_refund_id=record.id,
                    request=SimpleNamespace(user=None),
                    source=SOURCE,
                    on_settled=None,
                )
            except _ExpiredRowChanged:
                self.stdout.write(f"{label}: row changed concurrently; skipped")
                return "ambiguous"
            if receipt.refund.status != Refund.Status.PROCESSED:
                # The provider has the money but the settle recheck refused to
                # call it PROCESSED (settle_overdrawn): leave the operator
                # signal the row already carries, never claim adoption.
                self.stdout.write(
                    f"{label}: gateway refund {record.id} found but the row "
                    f"settled {receipt.refund.status} "
                    f"({receipt.refund.failure_code}); operator review"
                )
                return "ambiguous"
            self._audit(
                "payment.refund_reconcile_adopted",
                order,
                {
                    "refund_id": row.pk,
                    "gateway_refund_id": record.id,
                    "amount": str(row.amount),
                },
            )
            self.stdout.write(
                f"{label}: adopted gateway refund {record.id} and settled PROCESSED"
            )
            return "adopted"

        # Verified absence: the listing is complete and authoritative, but an
        # in-flight request could still land after it, so only an attempt older
        # than the socket-timeout grace is provably finished.
        if row.gateway_attempted_at is not None and (
            row.gateway_attempted_at > now - ABSENCE_GRACE
        ):
            self.stdout.write(
                f"{label}: attempt is younger than the absence grace window; "
                "wait, then re-run"
            )
            return "ambiguous"
        if dry_run:
            self.stdout.write(
                f"{label}: no gateway refund matches; would re-arm the reservation"
            )
            return "rearmed"
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            fresh = Refund.objects.select_for_update().get(pk=row.pk)
            if (
                fresh.status != Refund.Status.FAILED
                or fresh.failure_code != Refund.FailureCode.RECONCILE_REQUIRED
            ):
                self.stdout.write(f"{label}: row changed concurrently; skipped")
                return "ambiguous"
            updated = _transition_refund(
                fresh,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="expired_reopen_verified",
                reserved_until=timezone.now() + RESERVATION_TTL,
                failure_code=None,
                claim_token=None,
                updated_at=timezone.now(),
            )
            if updated != 1:
                self.stdout.write(f"{label}: row changed concurrently; skipped")
                return "ambiguous"
            self._audit(
                "payment.refund_reconcile_verified_absent",
                locked_order,
                {"refund_id": row.pk, "amount": str(row.amount)},
            )
        self.stdout.write(
            f"{label}: verified absent at the gateway; reservation re-armed"
        )
        return "rearmed"

    @staticmethod
    def _audit(event_type, order, detail):
        try:
            with transaction.atomic():
                AuditEvent.record(event_type, order=order, detail=detail)
        except Exception:
            logger.exception("Could not record %s for order %s", event_type, order.pk)
