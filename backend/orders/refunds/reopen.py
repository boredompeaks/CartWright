"""Verify an unresolved attempt at the provider before reopening its row."""

from types import SimpleNamespace

from django.db import transaction
from django.utils import timezone

import orders.refunds.gateway as gateway
import orders.refunds.outcome as outcome
from common.backoff import repeat_due
from common.models import AuditEvent
from common.money import quantize_money

from .._deadlock import with_deadlock_retries
from ..models import Order, Refund
from ..provider import ProviderRefundNotFound, ProviderUnavailable
from ._log import logger
from .admission import refuse_other_request
from .attribution import (
    EchoNotAdoptable,
    ExpiredRowChanged,
    attach_gateway_id,
    echo_candidate,
    expired_attempt,
    held_elsewhere,
    listed_attempt_refund,
    record_attempt_note,
    record_binds_row,
    record_is_owned_by,
)
from .audit import record_reopen_blocked
from .errors import ListingInconclusive, RefundGatewayError, RefundGatewayFailed
from .fsm import transition_refund
from .values import RESERVATION_TTL, RefundReceipt, Reservation

ECHO_UNPROVEN_EVENT = "payment.refund_echo_unproven"


def raise_if_not_paid(receipt):
    # task: PR193-delta4 -- a fresh settle_overdrawn surfaces as failure, not as a
    # success receipt (returns/admin/API).
    refund = receipt.refund
    if refund.failure_code == Refund.FailureCode.GATEWAY_FAILED:
        raise RefundGatewayFailed(
            f"gateway refund {refund.gateway_refund_id} failed at the gateway"
        )
    if (
        not receipt.replayed
        and refund.status == Refund.Status.FAILED
        and refund.failure_code == Refund.FailureCode.SETTLE_OVERDRAWN
    ):
        raise RefundGatewayError(
            "Refund settled at the gateway but exceeds the available "
            "balance (settle_overdrawn); operator review required."
        )


def recover_and_settle(
    *,
    expired,
    order,
    echo_pk,
    gateway_refund_id,
    request,
    source,
    on_settled,
    status="processed",
):
    """Drop a verified echo and apply the gateway's ``status`` to the attempt,
    in one transaction.

    The caller has proven the echo is this attempt's money. An echo is booked
    money, so only a ``processed`` answer may replace it.

    One transaction, so a crash cannot delete the echo and lose the only ledger
    row for moved money. Order lock first. A vanished echo raises
    ``EchoNotAdoptable`` before any write.
    """

    def _once():
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            expired.refresh_from_db()
            if echo_pk is not None:
                echoes = Refund.objects.select_for_update().filter(pk=echo_pk)
                if echoes.first() is None:
                    raise EchoNotAdoptable("the echo row vanished")
                if status != "processed":
                    raise EchoNotAdoptable(
                        f"gateway refund {gateway_refund_id} is {status!r} but "
                        "already booked; operator review"
                    )
                logger.info(
                    "Refund %s recovery coalescing webhook echo %s "
                    "(gateway %s) onto the expired attempt.",
                    expired.pk,
                    echo_pk,
                    gateway_refund_id,
                )
                Refund.objects.filter(pk=echo_pk).delete()
            updated = transition_refund(
                expired,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="expired_reopen_verified",
                gateway_refund_id=gateway_refund_id,
                reserved_until=timezone.now() + RESERVATION_TTL,
                failure_code=None,
                reconciled_absent_at=None,
            )
            if updated != 1:
                raise ExpiredRowChanged
            return outcome.apply_gateway_status(
                Reservation(
                    refund=expired,
                    order=locked_order,
                    remaining=locked_order.refundable_remaining,
                    replayed=False,
                    # The echo already booked this money: refusing the row as
                    # overdrawn would leave it recorded nowhere.
                    issued_at_gateway=echo_pk is not None,
                ),
                gateway_refund_id,
                status,
                request=request,
                source=source,
                on_settled=on_settled,
            )

    return with_deadlock_retries(_once, attempts=3)


def settle_echoed_attempt(row, *, source):
    """Settle a swept attempt whose refund the webhook recorded as its own row.

    The provider listing proves which echo carries the attempt note; the stored
    delivery does not keep it. Returns the receipt, or None when nothing is
    proven or the last listing that proved nothing is too recent to repeat.
    Raises ``RefundGatewayError`` when the listing cannot answer.
    """
    order = row.order
    echoes = Refund.objects.filter(
        order=order,
        status=Refund.Status.PROCESSED,
        idempotency_key__isnull=True,
        gateway_refund_id__isnull=False,
        amount=row.amount,
    )
    if not echoes.exists() or not _listing_due(row, echoes):
        return None
    try:
        listed = listed_attempt_refund(order, row)
    except ListingInconclusive:
        _note_unproven(row)
        raise
    gateway_refund_id = listed.id if listed else None
    echo = echoes.filter(gateway_refund_id=gateway_refund_id).first()
    if echo is None:
        _note_unproven(row)
        return None
    try:
        return recover_and_settle(
            expired=row,
            order=order,
            echo_pk=echo.pk,
            gateway_refund_id=gateway_refund_id,
            request=SimpleNamespace(user=None),
            source=source,
            on_settled=None,
        )
    except (ExpiredRowChanged, EchoNotAdoptable):
        return None


def _listing_due(row, echoes):
    """False while a listing that proved nothing is still recent enough to trust."""
    asked = list(
        AuditEvent.objects.filter(
            order=row.order,
            event_type=ECHO_UNPROVEN_EVENT,
            detail__refund_id=row.pk,
        ).values_list("created_at", flat=True)
    )
    if not asked or echoes.filter(created_at__gt=max(asked)).exists():
        return True
    return repeat_due(asked, now=timezone.now(), first_wait=RESERVATION_TTL)


def _note_unproven(row):
    AuditEvent.record(
        ECHO_UNPROVEN_EVENT, order=row.order, detail={"refund_id": row.pk}
    )


def _fetch_expired_refund(request, order, expired, gateway_refund_id, source):
    """The provider's record for an expired attempt; None when it has none.

    Any other failure is ambiguous: audited, raised, and the row stays expired.
    """
    try:
        return gateway.fetch_refund(order.razorpay_payment_id, gateway_refund_id)
    except ProviderRefundNotFound:
        logger.info(
            "Refund %s (order %s) reservation_expired verified absent at "
            "provider; reopen allowed.",
            expired.pk,
            order.pk,
        )
        return None
    except ProviderUnavailable as exc:
        detail = f"provider refund lookup unavailable ({exc})"
        record_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(str(exc)) from exc
    except Exception as exc:
        detail = f"provider refund lookup failed ({type(exc).__name__}: {exc})"
        record_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc


def _settle_verified(
    *, request, order, expired, echo_pk, gateway_refund_id, status, source, on_settled
):
    """Apply what the provider says about an attempt it holds."""
    try:
        return recover_and_settle(
            expired=expired,
            order=order,
            echo_pk=echo_pk,
            gateway_refund_id=gateway_refund_id,
            request=request,
            source=source,
            on_settled=on_settled,
            status=status,
        )
    except (ExpiredRowChanged, EchoNotAdoptable) as exc:
        detail = f"verification could not be applied ({exc!r})"
        record_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(detail) from None


def _require_decisive_listing(request, order, expired, source):
    """Refuse the reopen while the list cannot say what the attempt did."""
    if expired.gateway_attempted_at is None:
        return
    try:
        listed_attempt_refund(order, expired)
    except RefundGatewayError as exc:
        record_reopen_blocked(request, expired, order, str(exc), source)
        raise


def verify_expired_reopen(
    *,
    request,
    order_id,
    idempotency_key,
    source,
    on_settled,
    amount=None,
    reason="",
    key_is_identity=False,
    keep_undecided_failed=False,
):
    """Check an unresolved row at the provider before any reopen.

    Runs outside every lock. Returns ``(receipt, verified)``: a receipt when
    the provider already settled it, ``(None, True)`` when the reopen is safe,
    ``(None, False)`` when there is nothing to check. Anything else raises.

    A receipt is refused for another amount or reason unless ``key_is_identity``,
    but only after the settlement: money the provider moved is always recorded.

    The network call must never park the order row. An echo is adopted only when
    its attempt note names this row. One naming another attempt is ignored; one
    with no note may be either, so nothing is sent.

    ``keep_undecided_failed`` also asks the listing before allowing a reopen. An
    unattended retry needs it: each reopen leaves the row PENDING, where no
    operator command acts, and the next tick reopens it again.
    """
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return None, False
    expired = expired_attempt(order, idempotency_key)
    if expired is None:
        return None, False
    if (
        expired.failure_code == Refund.FailureCode.SETTLE_OVERDRAWN
        and quantize_money(expired.amount) > order.refundable_remaining
    ):
        # PR193-delta3: still overdrawn stays FAILED quietly, with no fetch.
        logger.info(
            "Refund %s settle_overdrawn still exceeds available %s "
            "for order %s; stays FAILED for a later reconcile.",
            expired.pk,
            order.refundable_remaining,
            order.pk,
        )
        if not key_is_identity:
            refuse_other_request(order, expired, amount=amount, reason=reason)
        return RefundReceipt(refund=expired, order=order, replayed=True), True
    # Lost-response recovery (#189): with #168 the webhook echo lands as its own
    # PROCESSED row while this reservation never learned the provider id. The echo
    # is only a candidate until the fetch and clean binding below verify it.
    echo_pk, echo_gateway_id = echo_candidate(order, expired) or (None, None)
    record = _fetch_expired_refund(
        request,
        order,
        expired,
        expired.gateway_refund_id or echo_gateway_id,
        source,
    )
    if record is None:
        if keep_undecided_failed:
            _require_decisive_listing(request, order, expired, source)
        return None, True
    if echo_gateway_id and not record_is_owned_by(record, expired):
        # task: PR299-r5-ownership -- adopting another attempt's echo would settle
        # this row with its money and leave our own remainder unpaid.
        if record_attempt_note(record) is not None:
            if keep_undecided_failed:
                _require_decisive_listing(request, order, expired, source)
            return None, True
        detail = (
            f"gateway refund {echo_gateway_id} carries no attempt note and may be "
            "this attempt's"
        )
        record_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(detail)

    gateway_refund_id = record.id or expired.gateway_refund_id or echo_gateway_id
    if record_binds_row(record, order, expired, gateway_refund_id) and not (
        held_elsewhere(expired, gateway_refund_id)
    ):
        receipt = _settle_verified(
            request=request,
            order=order,
            expired=expired,
            echo_pk=echo_pk,
            gateway_refund_id=gateway_refund_id,
            status=record.status,
            source=source,
            on_settled=on_settled,
        )
        if not key_is_identity:
            # A failed settlement outranks a mismatch: it needs an operator.
            raise_if_not_paid(receipt)
            refuse_other_request(order, expired, amount=amount, reason=reason)
        return receipt, True

    # At the provider but not bindable (amount, currency or payment differ, or
    # another attempt holds it): keep
    # FAILED and surface ambiguous instead of reopening.
    attach_gateway_id(expired, gateway_refund_id)
    detail = (
        f"gateway refund {gateway_refund_id} exists at the provider "
        f"(status {record.status!r}) but does not cleanly bind to the "
        f"expired row"
    )
    record_reopen_blocked(request, expired, order, detail, source)
    raise RefundGatewayError(detail)
