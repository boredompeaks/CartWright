"""``manage.py reconcile_refund_attempts [--order ID] [--dry-run]``.

``--refund ID --done GATEWAY_REFUND_ID`` and ``--refund ID --no-money-moved``
record what an operator read on the gateway dashboard, for an attempt the listing
cannot decide. ``--no-money-moved`` closes the attempt: it is never sent again.
It also closes a PENDING row whose gateway refund id the gateway says it does not
know; an error or a timeout refuses.

Resolve FAILED ``reconcile_required`` refund rows against the provider. Such a
row means: a gateway request may have moved money, no gateway id is bound, and
the refund admission gate is blocking the order until this command answers.
It never guesses from local state - the provider listing is the oracle:

* exactly one refund for the payment matches the row's amount and currency
  and is unbound, or bound only to the row a webhook recorded for it: bind its
  id. ``processed`` settles the row PROCESSED through the normal settlement path
  (payment dimension, audit, event), ``pending`` holds it until the gateway
  decides, ``failed`` releases it and tells staff;
* no listed refund can be this attempt's: after a grace window longer than
  the provider socket timeout, the attempt provably moved nothing. The row
  stays FAILED reconcile_required for its trail, but ``reconciled_absent_at``
  is set so it stops blocking admission; a later gateway attempt for the same
  row clears the proof again;
* several matches, a match with any other status, a bound gateway id or an unreadable
  listing: report it and change nothing. Ambiguity keeps the gate closed.

A row whose refunds cannot be listed is reported and left alone, the others are
still handled, and the command then exits 1: an empty answer from an adapter that
cannot answer is not proof.
``--dry-run`` prints the same decisions without writing.
"""

import logging
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.models import AuditEvent
from common.money import quantize_money, to_minor_units
from orders.models import Order, Refund
from orders.provider import (
    ProviderRefundNotFound,
    get_provider_adapter,
    list_refunds_for_payment,
)
from orders.refunds import (
    EchoNotAdoptable,
    ExpiredRowChanged,
    amount_rules_out,
    gateway_refund_key,
    record_attempt_note,
    record_is_owned_by,
    record_settles_row,
    recover_and_settle,
    transition_refund,
)

logger = logging.getLogger(__name__)

SOURCE = "RECONCILE"
# A listing that runs while the gateway request is still in flight proves
# nothing. The socket timeout bounds one request; the margin covers the
# response/connection tail before absence is trusted.
ABSENCE_GRACE = timedelta(seconds=settings.RAZORPAY_TIMEOUT + 60)


def _echoes_of(row):
    """Rows a webhook recorded for money that may be this attempt's."""
    return Refund.objects.filter(
        order_id=row.order_id,
        status=Refund.Status.PROCESSED,
        idempotency_key__isnull=True,
        amount=row.amount,
    )


def _ids_bound_elsewhere(row):
    """Gateway refund ids that belong to another row.

    An echo is not a rival: the attempt note on the listed refund decides.
    """
    return set(
        Refund.objects.exclude(pk=row.pk)
        .exclude(pk__in=_echoes_of(row).values("pk"))
        .exclude(gateway_refund_id__isnull=True)
        .exclude(gateway_refund_id="")
        .values_list("gateway_refund_id", flat=True)
    )


def _classify(record, *, currency, expected_minor, expected_note, bound):
    """How one listed refund bears on an attempt.

    Returns ``(is_candidate, why_undecidable)``; ``(False, None)`` means the
    record is provably not this attempt's.
    """
    note = record_attempt_note(record)
    amount_matches = (
        not isinstance(record.amount_minor, bool)
        and isinstance(record.amount_minor, int)
        and isinstance(record.currency, str)
        and record.amount_minor == expected_minor
        and record.currency.upper() == str(currency).upper()
    )
    # Another attempt's refund is proven by its own note. With no note it cannot
    # be attributed here, and only a different amount rules it out, even when its
    # gateway id is already bound to another row.
    if note is None:
        if amount_rules_out(record, currency=currency, expected_minor=expected_minor):
            return False, None
        return False, (
            "has no attempt note, so it cannot be excluded as this attempt's refund"
        )
    if note != expected_note:
        return False, None
    if record.id in bound:
        return False, "its gateway id is already bound to another row"
    if amount_matches:
        return True, None
    return (
        False,
        "carries this attempt's note but its amount or currency cannot be bound",
    )


def _sort_records(records, *, payment_id, **expected):
    """Split a payment's listing into candidates and ``(record, why)`` pairs."""
    candidates = []
    undecidable = []
    for record in records:
        if not record.id:
            continue
        if record.payment_id and record.payment_id != payment_id:
            continue
        is_candidate, why = _classify(record, **expected)
        if is_candidate:
            candidates.append(record)
        elif why is not None:
            undecidable.append((record, why))
    return candidates, undecidable


def _within_grace(attempted_at, now):
    """True while the gateway request could still be in flight."""
    return attempted_at is not None and attempted_at > now - ABSENCE_GRACE


def _proof_still_applies(fresh, listed, now):
    """True when the listing taken for ``listed`` still describes ``fresh``.

    A retry since that snapshot is a different attempt, whose money the
    listing says nothing about.
    """
    return (
        # The listing was taken against `listed`'s marker. An attempt made since then
        # (marker moved, lapsed, swept back) may have moved money the snapshot never
        # saw, so proving absence would clear its block. The grace is re-checked on
        # the FRESH marker for the same reason.
        fresh.status == listed.status
        and fresh.failure_code == listed.failure_code
        and fresh.reconciled_absent_at is None
        and fresh.gateway_attempted_at == listed.gateway_attempted_at
        and fresh.gateway_refund_id == listed.gateway_refund_id
        and not _within_grace(fresh.gateway_attempted_at, now)
    )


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
            help="Report what would be adopted/verified without writing.",
        )
        parser.add_argument(
            "--refund",
            type=int,
            default=None,
            help="The attempt to record by hand, with --done or --no-money-moved.",
        )
        by_hand = parser.add_mutually_exclusive_group()
        by_hand.add_argument(
            "--done",
            metavar="GATEWAY_REFUND_ID",
            help="The gateway dashboard shows this refund as processed.",
        )
        by_hand.add_argument(
            "--no-money-moved",
            action="store_true",
            help="Close this attempt for good: the gateway dashboard shows no money "
            "paid for it. It is never sent again. Also for a pending refund whose "
            "id the gateway says it does not know.",
        )

    def handle(self, *args, **options):
        by_hand = bool(options["done"] or options["no_money_moved"])
        if by_hand != (options["refund"] is not None):
            raise CommandError("--refund goes with --done or --no-money-moved")
        try:
            if by_hand:
                self._record_by_hand(
                    options["refund"],
                    done=options["done"],
                    dry_run=options["dry_run"],
                )
            else:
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
            reconciled_absent_at__isnull=True,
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
        self._listing_error = None
        outcomes = Counter(
            self._resolve(row, adapter, now=now, dry_run=dry_run) for row in rows
        )
        self.stdout.write(
            f"reconciled {len(rows)} refund attempt(s): adopted "
            f"{outcomes['adopted']}, verified absent {outcomes['verified_absent']}"
        )
        if outcomes["unlisted"]:
            raise CommandError(
                f"gateway refund listing failed for {outcomes['unlisted']} "
                f"attempt(s): {self._listing_error}. Check each on the gateway dashboard, then record it "
                "with --refund ID and --done or --no-money-moved."
            )

    def _resolve(self, row, adapter, *, now, dry_run):
        """Decide one row: "adopted", "verified_absent" or "ambiguous"."""
        order = row.order
        label = f"refund {row.pk} (order {order.pk}, {row.amount} {order.currency})"
        if not order.razorpay_payment_id:
            self.stdout.write(f"{label}: no gateway payment; operator review")
            return "ambiguous"
        try:
            records = list_refunds_for_payment(adapter, order.razorpay_payment_id)
        except Exception as exc:
            logger.warning("Refund listing failed for %s", label, exc_info=True)
            self.stdout.write(f"{label}: gateway refund listing failed: {exc}")
            self._listing_error = exc
            return "unlisted"
        bound = _ids_bound_elsewhere(row)
        try:
            expected_minor = to_minor_units(quantize_money(row.amount), order.currency)
        except Exception as exc:
            self.stdout.write(f"{label}: amount has no minor unit ({exc})")
            return "ambiguous"

        candidates, undecidable = _sort_records(
            records,
            payment_id=order.razorpay_payment_id,
            currency=order.currency,
            expected_minor=expected_minor,
            expected_note=gateway_refund_key(row),
            bound=bound,
        )
        if len(candidates) > 1 or (candidates and undecidable):
            ids = ", ".join(str(record.id) for record in candidates)
            self.stdout.write(
                f"{label}: {len(candidates)} attributable gateway refund(s) "
                f"({ids or 'none'}) and {len(undecidable)} undecidable; "
                "operator review"
            )
            return "ambiguous"
        if undecidable:
            record, why = undecidable[0]
            self.stdout.write(
                f"{label}: gateway refund {record.id} {why}; operator review"
            )
            return "ambiguous"
        if candidates:
            return self._adopt(row, candidates[0], label, dry_run=dry_run)
        return self._record_absence(row, label, now=now, dry_run=dry_run)

    def _record_by_hand(self, refund_pk, *, done, dry_run):
        open_to_hand = Q(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
            reconciled_absent_at__isnull=True,
        )
        if not done:
            open_to_hand |= Q(
                status=Refund.Status.PENDING, gateway_refund_id__isnull=False
            )
        row = (
            Refund.objects.filter(open_to_hand, pk=refund_pk)
            .select_related("order")
            .first()
        )
        if row is None:
            raise CommandError(
                f"refund {refund_pk} is not an unresolved attempt. If it is still "
                "pending, run sweep_refund_reservations: it settles a refund the "
                "gateway holds, and marks a lapsed one that has no refund id."
            )
        label = f"refund {row.pk} (order {row.order_id}, {row.amount})"
        adapter = get_provider_adapter()
        if done:
            self._record_done(row, done, adapter, label, dry_run=dry_run)
        else:
            self._record_no_money_moved(row, adapter, label, dry_run=dry_run)

    def _record_done(self, row, gateway_refund_id, adapter, label, *, dry_run):
        order = row.order
        if gateway_refund_id in _ids_bound_elsewhere(row):
            raise CommandError(f"{gateway_refund_id} is recorded on another refund")
        try:
            record = adapter.fetch_refund(order.razorpay_payment_id, gateway_refund_id)
        except Exception as exc:
            raise CommandError(
                f"{label}: the gateway did not return {gateway_refund_id}: {exc!r}"
            ) from exc
        note = record_attempt_note(record)
        if (
            record.id != gateway_refund_id
            or not record_settles_row(record, order, row, gateway_refund_id)
            or note not in (None, gateway_refund_key(row))
        ):
            raise CommandError(
                f"{label}: {gateway_refund_id} is not a processed refund of this "
                "amount for this attempt"
            )
        if self._adopt(row, record, label, dry_run=dry_run) != "adopted":
            raise CommandError(f"{label}: not recorded")

    def _record_no_money_moved(self, row, adapter, label, *, dry_run):
        """Close the attempt on the operator's word, checked where possible.

        Nothing sends a closed attempt again, so a gateway that would replay it,
        or has not failed it yet, cannot turn it into a second refund.
        """
        if row.gateway_refund_id:
            self._require_nothing_paid(row, adapter, label)
        if callable(getattr(adapter, "list_refunds_for_payment", None)):
            try:
                records = list_refunds_for_payment(
                    adapter, row.order.razorpay_payment_id
                )
            except Exception as exc:
                raise CommandError(
                    f"{label}: the gateway listing failed, try again: {exc}"
                ) from exc
            named = [
                r
                for r in records
                if record_is_owned_by(r, row) or r.id == row.gateway_refund_id
            ]
            paid = [f"{r.id} ({r.status})" for r in named if r.status != "failed"]
            if paid:
                raise CommandError(
                    f"{label}: the gateway lists {', '.join(paid)} for this attempt. "
                    "Wait until it is processed or failed."
                )
        if not self._release(
            row,
            label,
            now=timezone.now(),
            dry_run=dry_run,
            event="payment.refund_reconcile_no_money_moved",
            would="would close the attempt as no money moved",
            done="closed as no money moved; it is never sent again. If money is "
            "still owed, issue a new refund",
            failure_code=Refund.FailureCode.RELEASED,
            reserved_until=None,
            claim_token=None,
        ):
            raise CommandError(f"{label}: not recorded")

    def _require_nothing_paid(self, row, adapter, label):
        """Refuse unless the gateway says the refund this row holds paid nothing.

        "No refund with that id" is that answer; no answer is not. A pending row
        it does know is left to the sweep.
        """
        gateway_refund_id = row.gateway_refund_id
        try:
            record = adapter.fetch_refund(
                row.order.razorpay_payment_id, gateway_refund_id
            )
        except ProviderRefundNotFound:
            return
        except Exception as exc:
            raise CommandError(
                f"{label}: the gateway did not return {gateway_refund_id}, try "
                f"again: {exc!r}"
            ) from exc
        if row.status == Refund.Status.PENDING:
            raise CommandError(
                f"{label}: the gateway knows {gateway_refund_id} "
                f"({record.status!r}); sweep_refund_reservations settles it once "
                "it is processed or failed."
            )
        if (record.id, record.status) != (gateway_refund_id, "failed"):
            raise CommandError(
                f"{label}: the gateway shows {gateway_refund_id} as "
                f"{record.status!r}, not failed. If it is processed, record it with "
                "--done; otherwise wait."
            )

    def _adopt(self, row, record, label, *, dry_run):
        """Settle the row under the one gateway refund that is provably its own."""
        order = row.order
        if record.status not in ("processed", "pending", "failed"):
            self.stdout.write(
                f"{label}: gateway refund {record.id} is "
                f"{record.status!r}; operator review"
            )
            return "ambiguous"
        echo = _echoes_of(row).filter(gateway_refund_id=record.id).first()
        if echo is not None and record.status != "processed":
            self.stdout.write(
                f"{label}: gateway refund {record.id} is {record.status!r} but "
                "already booked; operator review"
            )
            return "ambiguous"
        if dry_run:
            self.stdout.write(f"{label}: would adopt gateway refund {record.id}")
            return "adopted"
        try:
            receipt = recover_and_settle(
                expired=row,
                order=order,
                echo_pk=echo.pk if echo else None,
                gateway_refund_id=record.id,
                request=SimpleNamespace(user=None),
                source=SOURCE,
                on_settled=None,
                status=record.status,
            )
        except (ExpiredRowChanged, EchoNotAdoptable):
            self.stdout.write(f"{label}: row changed concurrently; skipped")
            return "ambiguous"
        if receipt.refund.awaits_gateway:
            self.stdout.write(
                f"{label}: gateway refund {record.id} is pending; held until the "
                "gateway decides"
            )
            return "pending"
        if receipt.refund.failure_code == Refund.FailureCode.GATEWAY_FAILED:
            self.stdout.write(
                f"{label}: gateway refund {record.id} failed; the amount can be "
                "refunded again"
            )
            return "failed"
        if receipt.refund.status != Refund.Status.PROCESSED:
            # The settle recheck refused it (settle_overdrawn): the row keeps
            # the operator signal, so never claim adoption.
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

    def _record_absence(self, row, label, *, now, dry_run):
        """Record that no listed refund can be this attempt's.

        The row stays FAILED reconcile_required: the same-key retry is what
        re-verifies and executes it.
        """
        # Verified absence: the listing is complete and nothing in it can be this
        # attempt's refund. Only the proof is recorded. A re-armed PENDING row would
        # have no executor and would lapse back into reconciliation.
        released = self._release(
            row,
            label,
            now=now,
            dry_run=dry_run,
            event="payment.refund_reconcile_verified_absent",
            would="no gateway refund can be this attempt; would record verified "
            "absence",
            done="verified absent at the gateway; admission block cleared for this "
            "attempt",
        )
        return "verified_absent" if released else "ambiguous"

    def _release(self, row, label, *, now, dry_run, event, would, done, **fields):
        """Stop ``row`` blocking the order; False when it was left as it was."""
        if _within_grace(row.gateway_attempted_at, now):
            self.stdout.write(
                f"{label}: attempt is younger than the absence grace window; "
                "wait, then re-run"
            )
            return False
        if dry_run:
            self.stdout.write(f"{label}: {would}")
            return True
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=row.order.pk)
            fresh = Refund.objects.select_for_update().get(pk=row.pk)
            proof_now = timezone.now()
            updated = 0
            if _proof_still_applies(fresh, row, proof_now):
                updated = transition_refund(
                    fresh,
                    Refund.Status.FAILED,
                    expected_from=fresh.status,
                    attestation="reconcile_verified_absent",
                    reconciled_absent_at=proof_now,
                    # echo_candidate reads updated_at as its window close; a
                    # proof write must not widen it.
                    updated_at=fresh.updated_at,
                    **fields,
                )
            if updated != 1:
                self.stdout.write(f"{label}: row changed concurrently; skipped")
                return False
            self._audit(
                event,
                locked_order,
                {"refund_id": row.pk, "amount": str(row.amount)},
            )
        self.stdout.write(f"{label}: {done}")
        return True

    @staticmethod
    def _audit(event_type, order, detail):
        try:
            with transaction.atomic():
                AuditEvent.record(event_type, order=order, detail=detail)
        except Exception:
            logger.exception("Could not record %s for order %s", event_type, order.pk)
