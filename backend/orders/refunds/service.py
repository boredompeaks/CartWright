"""The two entry points: issue a refund now, or execute a queued reservation."""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from common.error_codes import ErrorCode
from common.money import quantize_money

from ..models import Order, Refund
from ._log import logger
from .admission import reserve_refund
from .errors import RefundRefused
from .execution import execute_reservation
from .ledger import echo_pairing
from .reopen import raise_if_not_paid, verify_expired_reopen
from .values import RefundReceipt, Reservation


def issue_refund(
    request,
    *,
    order_id,
    amount=None,
    reason="",
    idempotency_key=None,
    source="API",
    on_settled=None,
    key_is_identity=False,
    keep_undecided_failed=False,
):
    """Issue a refund against a captured payment.

    ``idempotency_key`` is required, so one operator action never moves money
    twice. Reusing it for another amount or reason is refused, unless the key is
    derived from the record being refunded (``key_is_identity``).
    ``on_settled(receipt)`` runs inside the settlement transaction.
    Raises ``RefundRefused``, ``RefundGatewayRefused`` or ``RefundGatewayError``.

    The receipt's row is PROCESSED only when the gateway reported it processed;
    PENDING with a gateway id means it is still on its way.

    A definitive refusal or failure releases the reservation; an ambiguous outcome
    keeps the row PENDING. Either way payment status and ``refunded_at`` are not
    touched. A failing ``on_settled`` rolls back only itself (savepoint).
    """
    # A programming error, not a domain refusal, so refused before any database work.
    idempotency_key = (
        idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    )
    if not idempotency_key:
        raise ValueError(
            "issue_refund requires an operator action id (idempotency_key)"
        )

    reason = (reason or "").strip() if isinstance(reason, str) else ""
    if not reason:
        # The reconciliation trail has to explain every refund, so the reason is
        # required.
        raise RefundRefused("A refund reason is required", code="invalid")

    # Outside every lock: an expired row may trace to a lost response that already
    # moved money, so it is never reopened blind.
    verified_receipt, expired_reopen_verified = verify_expired_reopen(
        request=request,
        order_id=order_id,
        idempotency_key=idempotency_key,
        source=source,
        on_settled=on_settled,
        amount=amount,
        reason=reason,
        key_is_identity=key_is_identity,
        keep_undecided_failed=keep_undecided_failed,
    )
    if verified_receipt is not None:
        raise_if_not_paid(verified_receipt)
        return verified_receipt

    reservation = reserve_refund(
        request,
        order_id=order_id,
        amount=amount,
        reason=reason,
        idempotency_key=idempotency_key,
        expired_reopen_verified=expired_reopen_verified,
        key_is_identity=key_is_identity,
    )
    if reservation.replayed:
        return RefundReceipt(
            refund=reservation.refund,
            order=reservation.order,
            replayed=True,
        )
    receipt = execute_reservation(
        reservation, request, source=source, on_settled=on_settled
    )
    raise_if_not_paid(receipt)
    return receipt


def execute_reserved_refund(request, *, refund_id, source="API", on_settled=None):
    """Execute one committed PENDING reservation (worker entry).

    Only the holder of ``claim_token`` may call the gateway. Returns None when
    another executor owns the row, it lapsed, or admission must defer.

    The claim re-admits against the CURRENT balance, may resize the row down, and
    takes a lease of at least ``2 * RAZORPAY_TIMEOUT + 60`` seconds.
    """
    refund = Refund.objects.filter(pk=refund_id).first()
    if refund is None or refund.status != Refund.Status.PENDING:
        return None
    # Lapsed: left to the sweep, then verification (#179).
    if refund.reserved_until is not None and refund.reserved_until <= timezone.now():
        return None
    token = uuid.uuid4().hex
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=refund.order_id)
        row = Refund.objects.select_for_update().get(pk=refund.pk)
        if row.status != Refund.Status.PENDING:
            return None
        now = timezone.now()
        if row.reserved_until is not None and row.reserved_until <= now:
            return None
        # Same admission rule as reserve_refund: no second call while another attempt
        # may have moved money without a gateway id.
        if Refund.unresolved_attempts(order, now=now, exclude_pk=row.pk).exists():
            raise RefundRefused(
                "This order has a refund attempt whose gateway outcome is "
                "unknown; reconcile it before refunding again",
                code="conflict",
                cause=ErrorCode.REFUND_PENDING,
            )
        # task: PR299-pair-identity -- an echo that may belong to another live
        # reservation has no identity: crediting it over-sizes this call, ignoring it
        # shrinks this intent. Defer instead of guessing.
        others, unattributable = echo_pairing(
            order,
            exclude_pks={row.pk},
            now=now,
            require_attempt_evidence=True,
        )
        if unattributable:
            logger.info(
                "Refund %s admission deferred for order %s: a keyless echo "
                "cannot be attributed to its reservation; retried once the "
                "reservation settles or this intent lapses.",
                row.pk,
                order.pk,
            )
            return None
        # PR193-delta3: one lease covering the gateway call, never shortened.
        lease_until = max(
            row.reserved_until or now,
            now + timedelta(seconds=2 * settings.RAZORPAY_TIMEOUT + 60),
        )
        claimed = Refund.objects.filter(
            pk=row.pk, status=Refund.Status.PENDING, claim_token__isnull=True
        ).update(claim_token=token, reserved_until=lease_until, updated_at=now)
        # Not claimed means another executor holds a live claim.
        if claimed != 1:
            return None
        # An already-issued row keeps the amount the provider paid.
        # task: PR299-worker -- an echo is already in refunded_total, so counting it and
        # its reservation would under-size this call. An echo committing after this
        # admission is not seen: settle can refuse an overdraw but not top up.
        # Order.refundable_remaining does not pair, and this path only clamps down.
        # task: PR356-r3 -- a row already issued at the gateway keeps the amount the
        # provider paid; this admission only re-claims it and finishes settlement.
        issued = row.gateway_refund_id is not None
        available = (
            quantize_money(order.total_amount) - Refund.refunded_total(order) - others
        )
        if not issued:
            if available <= Decimal("0.00"):
                raise RefundRefused(
                    "Order has no refundable balance left",
                    cause=ErrorCode.REFUND_OVER_BALANCE,
                )
            if quantize_money(row.amount) > available:
                if row.gateway_attempted_at is not None:
                    raise RefundRefused(
                        "This refund was already sent and now exceeds the "
                        "refundable balance; reconcile it instead of resending",
                        code="conflict",
                        cause=ErrorCode.REFUND_PENDING,
                    )
                # Re-admission resize: settle what is left, never stale.
                row.amount = available
                row.kind = Refund.Kind.FULL
                row.reserved_until = lease_until
                row.save(
                    update_fields=["amount", "kind", "reserved_until", "updated_at"]
                )
        row.claim_token = token
        row.reserved_until = lease_until
    return execute_reservation(
        Reservation(
            refund=row,
            order=order,
            remaining=available,
            replayed=False,
            claim_token=token,
            issued_at_gateway=issued,
        ),
        request,
        source=source,
        on_settled=on_settled,
    )
