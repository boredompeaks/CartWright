"""Admission: the one path that reserves refundable balance."""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from common.error_codes import ErrorCode
from common.money import is_exact_minor_units, quantize_money

from ..models import Order, Refund
from ..state import (
    COD_PAYMENT_STATUSES,
    PAYMENT_METHOD_COD,
    REFUND_TARGET_PAYMENT_STATUSES,
    payment_transition_allowed,
)
from ._log import logger
from .amounts import has_legacy_capture_scale, parse_amount
from .errors import RefundRefused
from .fsm import transition_refund
from .key_limits import lock_acting_key, refuse_over_key_limits
from .values import RESERVATION_TTL, Reservation


def _fingerprint_reason(reason):
    """The reason part of a key's fingerprint, ``(amount, reason)``.

    task: PR356-r5 -- SC-3.7 also names line allocation, which this write path
    does not carry. Both sides are stripped, as ``issue_refund`` stores it.
    """
    return (reason or "").strip()


def _claim_issued_marker(refund):
    """Claim a PENDING row the gateway already holds, or return None.

    task: PR356-r4 -- a PENDING row with a gateway id was issued but not settled.
    Any retry may finish it, one at a time, under the worker's claim; a live claim
    stays a refusal and recovers when its holder settles or the lease lapses.
    """
    if refund.gateway_refund_id is None or refund.claim_token is not None:
        return None
    now = timezone.now()
    token = uuid.uuid4().hex
    lease_until = max(
        refund.reserved_until or now,
        now + timedelta(seconds=2 * settings.RAZORPAY_TIMEOUT + 60),
    )
    claimed = Refund.objects.filter(
        pk=refund.pk,
        status=Refund.Status.PENDING,
        gateway_refund_id__isnull=False,
        claim_token__isnull=True,
    ).update(claim_token=token, reserved_until=lease_until, updated_at=now)
    if claimed != 1:
        return None
    refund.claim_token = token
    refund.reserved_until = lease_until
    return token


def _lock_order(order_id):
    """The order row, locked for the caller's transaction."""
    try:
        return Order.objects.select_for_update().get(id=order_id)
    except Order.DoesNotExist as error:
        raise RefundRefused("Order not found", code="not_found") from error


def _refuse_cash_on_delivery(order):
    """COD money never touched the gateway, so it is never refunded there."""
    if (
        order.payment_method == PAYMENT_METHOD_COD
        or order.payment_status in COD_PAYMENT_STATUSES
    ):
        raise RefundRefused(
            "Cash on delivery orders cannot be refunded through the payment gateway",
            code="invalid",
        )


_RELEASED_REFUSAL = (
    "This refund attempt was closed as no money moved and is never sent again. "
    "If the money is still owed, issue a new refund with a new Idempotency-Key."
)


_GATEWAY_FAILED_REFUSAL = (
    "The gateway failed this refund and no money moved. If it is still owed, "
    "issue a new refund with a new Idempotency-Key; for a return or a refund "
    "request, reject it and refund from the order."
)


_NEW_KEY_HINT = (
    "To retry that refund, send its original amount and reason; use a new "
    "Idempotency-Key for a new refund."
)


def matching_amount(order, reservation, amount):
    """A keyed retry's explicit amount must equal the stored one."""
    explicit_amount = parse_amount(amount, order.currency)
    if explicit_amount != quantize_money(reservation.amount):
        raise RefundRefused(
            f"Idempotency-Key was used with a different amount. {_NEW_KEY_HINT}",
            code="conflict",
            cause=ErrorCode.IDEMPOTENCY_KEY_REUSED,
        )
    return explicit_amount


def _refuse_other_reason(reservation, reason):
    if _fingerprint_reason(reservation.reason) != _fingerprint_reason(reason):
        raise RefundRefused(
            f"Idempotency-Key was used with a different reason. {_NEW_KEY_HINT}",
            code="conflict",
            cause=ErrorCode.IDEMPOTENCY_KEY_REUSED,
        )


def refuse_other_request(order, reservation, *, amount, reason):
    """A caller-chosen key belongs to the request it was chosen for."""
    if amount is not None:
        matching_amount(order, reservation, amount)
    _refuse_other_reason(reservation, reason)


def _replay_processed(order, reservation, *, amount, reason, key_is_identity):
    """A keyed retry of a settled refund: same row, no gateway call.

    A key a caller chose must come with the request it was chosen for. A key
    derived from the record being refunded names that one refund by itself, and
    its caller recomputes amount and reason, which the refund has since changed.
    """
    if not key_is_identity:
        refuse_other_request(order, reservation, amount=amount, reason=reason)
    logger.info(
        "Refund idempotency: refund %s replayed for order %s (Idempotency-Key)",
        reservation.id,
        order.pk,
    )
    return Reservation(
        refund=reservation,
        order=order,
        remaining=order.refundable_remaining,
        replayed=True,
    )


def _resume_pending(
    order, reservation, *, amount, reason, claim_issued, key_is_identity
):
    """A keyed retry of a PENDING row: refuse, or finish an issued marker.

    ``claim_issued=False`` is for enqueue-only callers, which cannot hand a
    claim to the worker.
    """
    if amount is not None:
        matching_amount(order, reservation, amount)
    if reservation.gateway_refund_id is not None:
        if not key_is_identity:
            _refuse_other_reason(reservation, reason)
        if not claim_issued:
            return Reservation(
                refund=reservation,
                order=order,
                remaining=order.refundable_remaining,
                replayed=False,
                issued_at_gateway=True,
            )
    claim_token = _claim_issued_marker(reservation)
    if claim_token is None:
        raise RefundRefused(
            "A refund with this idempotency key is already in progress. Retry "
            "later with the same key and body; use a new key only for a new "
            "refund.",
            code="conflict",
            cause=ErrorCode.REQUEST_IN_PROGRESS,
        )
    return Reservation(
        refund=reservation,
        order=order,
        remaining=order.refundable_remaining,
        replayed=False,
        claim_token=claim_token,
        issued_at_gateway=True,
    )


def _refuse_unresolved_attempts(order, *, exclude_pk):
    """Refuse while an earlier attempt may have moved money."""
    if Refund.unresolved_attempts(
        order, now=timezone.now(), exclude_pk=exclude_pk
    ).exists():
        raise RefundRefused(
            "This order has a refund attempt whose gateway outcome is "
            "unknown; reconcile it before refunding again",
            code="conflict",
            cause=ErrorCode.REFUND_PENDING,
        )


def _refundable_balance_or_refuse(order):
    """The balance a new attempt may draw on, or a refusal."""
    remaining = order.refundable_remaining
    if remaining <= Decimal("0.00"):
        raise RefundRefused(
            "Order has no refundable balance left", cause=ErrorCode.REFUND_OVER_BALANCE
        )

    # [R-10.1] Eligibility is asked of the state machine, not restated here: the
    # current payment status must declare an edge to a refunded status
    # (captured or partially_refunded today), so pending/failed are refused.
    if not any(
        payment_transition_allowed(order.payment_status, target)
        for target in REFUND_TARGET_PAYMENT_STATUSES
    ):
        raise RefundRefused(
            f"Order payment is '{order.payment_status}'; "
            f"only a captured payment can be refunded."
        )

    # No provider payment to reverse: never write a refund row no money moved behind.
    if not order.razorpay_payment_id:
        raise RefundRefused("Order has no captured payment to refund at the gateway")

    if has_legacy_capture_scale(order):
        raise RefundRefused(
            "This order was captured at the legacy currency scale; "
            "reconcile it with the gateway before refunding.",
            code="conflict",
        )
    return remaining


def _attempt_amount(order, reservation, amount, explicit_amount, remaining):
    """The money this attempt will ask the provider to move."""
    if reservation is not None:
        amount = (
            quantize_money(reservation.amount) if amount is None else explicit_amount
        )
    elif amount is None:
        amount = remaining
    else:
        amount = parse_amount(amount, order.currency)

    # The provider moves whole minor units: a rounded amount (0.60 JPY -> 1 JPY)
    # would record 0.60 while 1 was paid, leaving the balance wrong.
    if not is_exact_minor_units(amount, order.currency):
        raise RefundRefused(
            f"Refund of {amount} {order.currency} is not an exact number "
            f"of {order.currency} minor units",
            code="invalid",
        )

    # Retries too: another refund may have consumed money since the failed attempt.
    if amount > remaining:
        raise RefundRefused(
            f"Refund of {amount} exceeds the refundable balance of {remaining}",
            cause=ErrorCode.REFUND_OVER_BALANCE,
        )
    return amount


def _create_reservation(
    request,
    order,
    *,
    amount,
    remaining,
    reason,
    idempotency_key,
    reserved_until,
    api_key,
):
    """Insert the PENDING row for a new attempt."""
    reservation = Refund(
        order=order,
        amount=amount,
        reason=reason,
        kind=(Refund.Kind.FULL if amount == remaining else Refund.Kind.PARTIAL),
        actor=request.user,
        api_key=api_key,
        idempotency_key=idempotency_key,
    )
    transition_refund(
        reservation,
        Refund.Status.PENDING,
        expected_from=None,
        reserved_until=reserved_until,
    )
    return reservation


def _reopen_failed_row(
    request,
    reservation,
    *,
    reason,
    expired_reopen_verified,
    reserved_until,
    api_key,
):
    """Flip a FAILED row back into an active reservation."""
    attempted_at = reservation.gateway_attempted_at
    if reservation.failure_code == Refund.FailureCode.PROVIDER_REFUSED:
        attempted_at = None  # the refusal proved that attempt moved nothing
    if reservation.failure_code in (
        Refund.FailureCode.RESERVATION_EXPIRED,
        Refund.FailureCode.RECONCILE_REQUIRED,
    ):
        attestation = "expired_reopen_verified" if expired_reopen_verified else None
    else:
        attestation = "provider_refused_locked_retry"
    transition_refund(
        reservation,
        Refund.Status.PENDING,
        expected_from=Refund.Status.FAILED,
        attestation=attestation,
        reserved_until=reserved_until,
        failure_code=None,
        # Any old id is stale. An unknown attempt keeps its marker: a crash before
        # the next call must not read as an untouched expiry.
        gateway_refund_id=None,
        gateway_attempted_at=attempted_at,
        # A retry invalidates the absence proof.
        reconciled_absent_at=None,
        reason=reason,
        actor=request.user,
        # Counted against whoever moves the money now.
        api_key=api_key,
        # task: PR193-delta2 -- clear any stuck worker claim.
        claim_token=None,
    )


def reserve_refund(
    request,
    *,
    order_id,
    amount=None,
    reason="",
    idempotency_key=None,
    expired_reopen_verified=False,
    claim_issued=True,
    key_is_identity=False,
):
    """Reserve refundable balance for one gateway attempt.

    The one admission path. Locks the order, recomputes the balance and commits
    a PENDING row. A keyed retry of a PROCESSED row replays it, and is refused if
    it asks for another amount or reason unless ``key_is_identity``; of a PENDING
    row is refused unless the provider already paid it; of a FAILED row reuses it
    under the same amount and reason rule.

    The gateway call happens after this returns, outside the transaction and the
    lock. A lapsed PENDING row is never resurrected: its outcome is unknown.
    """
    with transaction.atomic():
        api_key = lock_acting_key(request, amount)
        order = _lock_order(order_id)
        _refuse_cash_on_delivery(order)

        # Every refund writer takes the order lock first, so the balance read here
        # holds until commit.
        order_refunds = list(Refund.objects.select_for_update().filter(order=order))

        reservation = None
        if idempotency_key is not None:
            reservation = next(
                (
                    row
                    for row in order_refunds
                    if row.idempotency_key == idempotency_key
                ),
                None,
            )

        explicit_amount = None
        if reservation is not None:
            if reservation.status == Refund.Status.PROCESSED:
                return _replay_processed(
                    order,
                    reservation,
                    amount=amount,
                    reason=reason,
                    key_is_identity=key_is_identity,
                )
            if reservation.status == Refund.Status.PENDING:
                return _resume_pending(
                    order,
                    reservation,
                    amount=amount,
                    reason=reason,
                    claim_issued=claim_issued,
                    key_is_identity=key_is_identity,
                )
            # FAILED: retry in place, the unique index owns this key. An expired row
            # only gets here after verify_expired_reopen checked the provider.
            if reservation.failure_code == Refund.FailureCode.RELEASED:
                raise RefundRefused(
                    _RELEASED_REFUSAL,
                    code="conflict",
                    cause=ErrorCode.REFUND_ATTEMPT_CLOSED,
                )
            if reservation.failure_code == Refund.FailureCode.GATEWAY_FAILED:
                raise RefundRefused(
                    _GATEWAY_FAILED_REFUSAL,
                    code="conflict",
                    cause=ErrorCode.REFUND_ATTEMPT_CLOSED,
                )
            if amount is not None:
                explicit_amount = matching_amount(order, reservation, amount)
            if not key_is_identity:
                _refuse_other_reason(reservation, reason)

        _refuse_unresolved_attempts(
            order,
            # A verified retry of the blocking row reuses the row and its provider
            # idempotency key, so it is not a new reservation.
            exclude_pk=(
                reservation.pk
                if reservation is not None and expired_reopen_verified
                else None
            ),
        )
        remaining = _refundable_balance_or_refuse(order)
        amount = _attempt_amount(order, reservation, amount, explicit_amount, remaining)
        if api_key is not None:
            refuse_over_key_limits(
                api_key, order, amount, reused_pk=reservation and reservation.pk
            )

        reserved_until = timezone.now() + RESERVATION_TTL
        if reservation is None:
            reservation = _create_reservation(
                request,
                order,
                amount=amount,
                remaining=remaining,
                reason=reason,
                idempotency_key=idempotency_key,
                reserved_until=reserved_until,
                api_key=api_key,
            )
        else:
            _reopen_failed_row(
                request,
                reservation,
                reason=reason,
                expired_reopen_verified=expired_reopen_verified,
                reserved_until=reserved_until,
                api_key=api_key,
            )

        return Reservation(
            refund=reservation,
            order=order,
            remaining=remaining,
            replayed=False,
        )
