"""Deciding whether an earlier attempt's money can be attributed to a row."""

from django.db.models import Q
from django.utils import timezone

import orders.refunds.gateway as gateway
from common.money import quantize_money

from ..models import Refund
from ..provider import REFUND_ATTEMPT_NOTE
from .amounts import minor_units
from .errors import RefundGatewayError
from .gateway import gateway_refund_key


class ExpiredRowChanged(Exception):
    """The expired row moved between verification and recovery."""


class EchoNotAdoptable(Exception):
    """The webhook echo cannot be proven to belong to this attempt."""


def echo_candidate(order, expired):
    """The keyless PROCESSED echo a lost response may have left, or None.

    A candidate only; the caller verifies it at the provider.
    """
    if expired.gateway_refund_id:
        return None
    if expired.reconciled_absent_at is not None:
        # A complete provider listing already proved this attempt moved nothing, so an
        # amount-only echo could be another attempt's money. The same-key retry reissues
        # under the row-derived key, which the provider dedupes.
        return None
    # The window closes at the sweep stamp (expired.updated_at): a real
    # lost-response echo lands while the reservation is still pending. Keyed rows
    # are independent attempts and must never be coalesced away.
    echo = (
        Refund.objects.filter(
            order=order,
            status=Refund.Status.PROCESSED,
            amount=expired.amount,
            gateway_refund_id__isnull=False,
            created_at__gte=expired.created_at,
            created_at__lte=expired.updated_at,
            idempotency_key__isnull=True,
        )
        .order_by("id")
        .first()
    )
    if echo is None:
        return None
    return echo.pk, echo.gateway_refund_id


def expired_attempt(order, idempotency_key):
    """The FAILED row on this key that must be verified before any reopen."""
    return (
        Refund.objects.filter(
            order=order,
            idempotency_key=idempotency_key,
            status=Refund.Status.FAILED,
            failure_code__in=(
                Refund.FailureCode.RESERVATION_EXPIRED,
                Refund.FailureCode.SETTLE_OVERDRAWN,
                # Possibly moved: same provider verification and row-derived key as
                # expiry.
                Refund.FailureCode.RECONCILE_REQUIRED,
            ),
        )
        .order_by("id")
        .first()
    )


def record_attempt_note(record):
    """The attempt note on a provider refund record, if any."""
    raw = getattr(record, "raw", None)
    notes = raw.get("notes") if isinstance(raw, dict) else None
    note = notes.get(REFUND_ATTEMPT_NOTE) if isinstance(notes, dict) else None
    return note if isinstance(note, str) else None


def record_is_owned_by(record, refund):
    """True only when the record's attempt note names ``refund``."""
    return record_attempt_note(record) == gateway_refund_key(refund)


def echo_may_belong_to_another(order, echo, *, exclude_pk):
    """True when another attempt could have issued the echo.

    A swept ``reconcile_required`` row may have moved money too, so any attempt
    that committed a gateway call counts. A known gateway id decides; otherwise
    amount plus attempt time. A PROCESSED row with another id cannot own it.
    """
    others = (
        Refund.objects.filter(order=order)
        .exclude(pk__in=[exclude_pk, echo.pk])
        .filter(
            Q(gateway_refund_id__isnull=False) | Q(gateway_attempted_at__isnull=False)
        )
        .order_by("pk")
    )
    for other in others:
        if other.gateway_refund_id:
            if other.gateway_refund_id == echo.gateway_refund_id:
                return True
            continue
        if other.status == Refund.Status.PROCESSED:
            continue
        if other.gateway_attempted_at is None:
            continue
        if quantize_money(other.amount) != quantize_money(echo.amount):
            continue
        if echo.created_at >= other.gateway_attempted_at:
            return True
    return False


def record_settles_row(record, order, expired, gateway_refund_id):
    """True when the provider record is processed and binds to this row."""
    try:
        return (
            bool(gateway_refund_id)
            and record.status == "processed"
            and not isinstance(record.amount_minor, bool)
            and isinstance(record.amount_minor, int)
            and record.amount_minor == minor_units(expired.amount, order.currency)
            and isinstance(record.currency, str)
            and record.currency.upper() == str(order.currency).upper()
            and (
                not record.payment_id or record.payment_id == order.razorpay_payment_id
            )
        )
    except Exception:
        return False


def listed_attempt_refund(order, refund):
    """The id of the refund the provider already made for this attempt, or None.

    Raises ``RefundGatewayError`` when the listing cannot answer, so the caller
    never sends again on a guess. A listing may lag a refund just created; the
    idempotency key covers that window.
    """
    try:
        records = gateway.list_refunds(order.razorpay_payment_id)
    except Exception as exc:
        raise RefundGatewayError(f"refund listing failed: {exc}") from exc
    named = [record for record in records if record_is_owned_by(record, refund)]
    if not named:
        return None
    if len(named) == 1 and record_settles_row(named[0], order, refund, named[0].id):
        return named[0].id
    ids = ", ".join(str(record.id) for record in named)
    raise RefundGatewayError(
        f"gateway refund(s) {ids} name this attempt but cannot settle it"
    )


def attach_gateway_id(expired, gateway_refund_id):
    """Record the provider id on a row that stays FAILED, when it is free."""
    if (
        gateway_refund_id
        and expired.gateway_refund_id != gateway_refund_id
        and not Refund.objects.filter(gateway_refund_id=gateway_refund_id)
        .exclude(pk=expired.pk)
        .exists()
    ):
        Refund.objects.filter(pk=expired.pk, status=Refund.Status.FAILED).update(
            gateway_refund_id=gateway_refund_id,
            updated_at=timezone.now(),
        )
