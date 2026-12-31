"""Deciding whether an earlier attempt's money can be attributed to a row."""

from django.utils import timezone

import orders.refunds.gateway as gateway

from ..models import Refund
from ..provider import REFUND_ATTEMPT_NOTE
from .amounts import minor_units
from .errors import ListingInconclusive, RefundGatewayError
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


def amount_rules_out(record, *, currency, expected_minor):
    """True only when the record's amount or currency is readable and differs."""
    amount = record.amount_minor
    if isinstance(amount, bool) or not isinstance(amount, int):
        return False
    if not isinstance(record.currency, str):
        return False
    return (amount, record.currency.upper()) != (expected_minor, str(currency).upper())


def record_settles_row(record, order, expired, gateway_refund_id):
    """True when the provider record is processed and binds to this row."""
    return record.status == "processed" and record_binds_row(
        record, order, expired, gateway_refund_id
    )


def held_elsewhere(refund, gateway_refund_id):
    """True when another attempt's row holds this gateway id. A webhook's own
    record of the refund carries no key and is not one."""
    return (
        Refund.objects.filter(gateway_refund_id=gateway_refund_id)
        .exclude(pk=refund.pk)
        .exclude(status=Refund.Status.PROCESSED, idempotency_key__isnull=True)
        .exists()
    )


def record_binds_row(record, order, expired, gateway_refund_id):
    """True when the record's money is this row's, whatever its status."""
    try:
        return (
            bool(gateway_refund_id)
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
    """The record of the refund the provider already holds for this attempt.

    None means a resend is safe. Raises ``RefundGatewayError`` when the listing
    cannot say, so the caller never sends again on a guess. A listing may lag a
    refund just created; the idempotency key covers that window.
    """
    try:
        records = gateway.list_refunds(order.razorpay_payment_id)
    except Exception as exc:
        raise RefundGatewayError(f"refund listing failed: {exc}") from exc
    named = [record for record in records if record_is_owned_by(record, refund)]
    if (
        len(named) == 1
        and record_binds_row(named[0], order, refund, named[0].id)
        and not held_elsewhere(refund, named[0].id)
    ):
        return named[0]
    if named:
        ids = ", ".join(str(record.id) for record in named)
        raise ListingInconclusive(
            f"gateway refund(s) {ids} name this attempt but cannot settle it"
        )
    expected_minor = minor_units(refund.amount, order.currency)
    unnoted = [
        str(record.id)
        for record in records
        if record_attempt_note(record) is None
        and not amount_rules_out(
            record, currency=order.currency, expected_minor=expected_minor
        )
    ]
    if unnoted:
        raise ListingInconclusive(
            f"gateway refund(s) {', '.join(unnoted)} carry no attempt note and may "
            "be this attempt's"
        )
    return None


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
