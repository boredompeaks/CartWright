"""Settlement: apply gateway-settled money in one short transaction."""

from django.db import transaction
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from common.money import quantize_money

from ..lifecycle import REFUND_SETTLED, LifecycleEvent, emit
from ..models import Order, Refund
from ._log import logger
from .amounts import minor_units
from .audit import record_overdrawn, record_settled
from .fsm import transition_refund
from .ledger import apply_refund_to_payment, unrepresented_reserved_total
from .values import RESERVATION_TTL, RefundReceipt


def run_on_settled(on_settled, receipt):
    """Run the caller's hook in a savepoint: its failure keeps the money."""
    if on_settled is None:
        return
    try:
        with transaction.atomic():
            on_settled(receipt)
    except Exception:
        logger.exception(
            "Refund settle hook failed for refund %s (order %s); "
            "settlement is kept, hook work is not.",
            receipt.refund.pk,
            receipt.order.pk,
        )


def _claim_lost(reservation):
    """True when a worker's claim token no longer owns the row."""
    return (
        reservation.claim_token is not None
        and not Refund.objects.filter(
            pk=reservation.refund.pk,
            status=Refund.Status.PENDING,
            claim_token=reservation.claim_token,
        ).exists()
    )


def _dropped_settle(refund, order):
    """The receipt for a settle that another path now accounts for."""
    logger.info(
        "Refund %s settle dropped: worker claim token no longer owns "
        "the row; the owning path accounts for the money.",
        refund.pk,
    )
    current = Refund.objects.filter(pk=refund.pk).first()
    return RefundReceipt(refund=current or refund, order=order, replayed=True)


def _coalesce_echo(order, refund, gateway_refund_id, now):
    """Free ``gateway_refund_id`` from any other row; return that row or None.

    A webhook may have bound the id first. A keyed row is restored to PENDING
    for its own call to finish; a keyless echo is deleted. Order lock held.
    """
    # A webhook for this refund may already have bound the provider id to another
    # row (the oldest same-amount pending one, or a fresh echo). Coalesce before
    # settlement writes the id, so the unique constraint cannot reject money the
    # provider already moved.
    echoed = (
        Refund.objects.filter(order=order, gateway_refund_id=gateway_refund_id)
        .exclude(pk=refund.pk)
        .first()
    )
    if echoed is not None:
        logger.critical(
            "Refund %s settled under gateway id %s already bound to "
            "refund %s by webhook; coalescing onto the settled attempt.",
            refund.pk,
            gateway_refund_id,
            echoed.pk,
        )
        if echoed.idempotency_key is not None:
            # After #168 webhook rows are keyless echoes; a keyed PROCESSED row is a
            # prior adoption, so its own attempt's PENDING reservation is restored.
            transition_refund(
                echoed,
                Refund.Status.PENDING,
                expected_from=echoed.status,
                attestation="coalesce_restore",
                gateway_refund_id=None,
                reserved_until=now + RESERVATION_TTL,
                failure_code=None,
                # task: PR193-delta2 -- restored row is reclaimable.
                claim_token=None,
                updated_at=now,
            )
        else:
            echoed.delete()
    return echoed


def _available_for_settle(order, refund, echoed, now):
    """What the order can still absorb for this row; None if not PENDING."""
    if not Refund.objects.filter(pk=refund.pk, status=Refund.Status.PENDING).exists():
        return None
    reserved_others = unrepresented_reserved_total(
        order,
        exclude_pks=({refund.pk, echoed.pk} if echoed is not None else {refund.pk}),
        now=now,
    )
    return (
        quantize_money(order.total_amount)
        - Refund.refunded_total(order)
        - reserved_others
    )


def _fail_if_overdrawn(
    *, reservation, order, available, gateway_refund_id, request, source, now
):
    """FAIL a row the balance cannot absorb; return its receipt, else None."""
    refund = reservation.refund
    amount = refund.amount
    # task: PR356-r3 -- a row already issued at the gateway moved exactly this
    # amount: settle it and let the post-settle total check stay loud. Failing it
    # would leave provider-paid money unrecorded.
    if (
        available is None
        or reservation.issued_at_gateway
        or quantize_money(amount) <= available
    ):
        return None
    overdrawn = transition_refund(
        refund,
        Refund.Status.FAILED,
        expected_from=Refund.Status.PENDING,
        failure_code=Refund.FailureCode.SETTLE_OVERDRAWN,
        gateway_refund_id=gateway_refund_id,
        reserved_until=None,
        expected_claim_token=reservation.claim_token,
        claim_token=None,
        updated_at=now,
    )
    if overdrawn != 1:
        return None
    logger.critical(
        "Refund %s settled at gateway %s but exceeds available "
        "balance %s for order %s; FAILED settle_overdrawn, "
        "operator review required.",
        refund.pk,
        gateway_refund_id,
        available,
        order.pk,
    )
    record_overdrawn(
        request,
        refund,
        order,
        amount=amount,
        gateway_refund_id=gateway_refund_id,
        available=available,
        source=source,
    )
    return RefundReceipt(refund=refund, order=order, replayed=False)


def _mark_processed(*, reservation, order, gateway_refund_id, now):
    """Write PROCESSED; return a receipt only when nothing may be booked."""
    refund = reservation.refund
    refund.order = order
    updated = transition_refund(
        refund,
        Refund.Status.PROCESSED,
        expected_from=Refund.Status.PENDING,
        gateway_refund_id=gateway_refund_id,
        reserved_until=None,
        expected_claim_token=reservation.claim_token,
        claim_token=None,
        updated_at=now,
    )
    if updated == 1:
        return None
    if reservation.claim_token is not None:
        return _dropped_settle(refund, order)
    logger.critical(
        "Refund %s settled at the gateway but its reservation was not "
        "PENDING (matched %s rows); forcing PROCESSED with gateway id %s.",
        refund.pk,
        updated,
        gateway_refund_id,
    )
    current_status = (
        Refund.objects.filter(pk=refund.pk).values_list("status", flat=True).first()
    )
    # (#183) Force whatever the row says now (attested); audit, payment and event
    # run only if this update actually transitions the row.
    forced = (
        transition_refund(
            refund,
            Refund.Status.PROCESSED,
            expected_from=current_status,
            attestation="force_settle",
            gateway_refund_id=gateway_refund_id,
            reserved_until=None,
            claim_token=None,
            updated_at=now,
        )
        if current_status is not None
        else 0
    )
    if forced != 1:
        logger.critical(
            "Refund %s could not be force-settled "
            "(matched %s rows); no payment/audit/event written.",
            refund.pk,
            forced,
        )
        current_refund = Refund.objects.filter(pk=refund.pk).first()
        return RefundReceipt(
            refund=current_refund or refund, order=order, replayed=False
        )
    return None


def settle_refund(
    *,
    reservation,
    gateway_refund_id,
    request,
    source,
    on_settled,
):
    """Apply a gateway-settled refund in one transaction, no network call.

    The money has already moved, so the row becomes PROCESSED with the order's
    payment status; hook and audit run inside, each in its own savepoint.
    """
    refund = reservation.refund
    amount = refund.amount
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=reservation.order.pk)
        now = timezone.now()
        # PR193-delta3: claim ownership first, so a lost claim never deletes the webhook
        # echo before discovering it lost.
        if _claim_lost(reservation):
            return _dropped_settle(refund, order)
        echoed = _coalesce_echo(order, refund, gateway_refund_id, now)
        overdrawn = _fail_if_overdrawn(
            reservation=reservation,
            order=order,
            available=_available_for_settle(order, refund, echoed, now),
            gateway_refund_id=gateway_refund_id,
            request=request,
            source=source,
            now=now,
        )
        if overdrawn is not None:
            return overdrawn
        unbooked = _mark_processed(
            reservation=reservation,
            order=order,
            gateway_refund_id=gateway_refund_id,
            now=now,
        )
        if unbooked is not None:
            return unbooked

        refund = Refund.objects.get(pk=refund.pk)
        # #183: the flip already happened, so an over-total sum is logged, never silent.
        settled_total = Refund.refunded_total(order)
        if settled_total > quantize_money(order.total_amount):
            logger.critical(
                "Refund %s settled but PROCESSED total %s now exceeds order "
                "%s total %s; operator review required.",
                refund.pk,
                settled_total,
                order.pk,
                order.total_amount,
            )
        # [R-8.16] Shared with the webhook, so both agree on what "refunded" means.
        payment_fields = apply_refund_to_payment(order, now=now)
        if payment_fields:
            order.save(update_fields=payment_fields)

        receipt = RefundReceipt(refund=refund, order=order, replayed=False)

        # The hook may fail but must never roll back money the provider has moved.
        run_on_settled(on_settled, receipt)

        # [6.12.6] Same transaction. A failed audit insert is logged, never rolls back
        # the money.
        record_settled(
            request,
            refund,
            order,
            amount=amount,
            gateway_refund_id=gateway_refund_id,
            source=source,
        )
        # Issue #110 R1/R2: durable intent in this transaction, not the on-commit
        # lifecycle hook, whose crash window would lose the mail.
        notifications.enqueue_durable(
            AuditEvent.EventType.REFUND_SETTLED,
            {
                "order": order,
                "refund_amount": f"{refund.amount} {order.currency}",
            },
            occurrence=gateway_refund_id,
        )
        emit(
            REFUND_SETTLED,
            LifecycleEvent(
                REFUND_SETTLED,
                order.pk,
                order.razorpay_payment_id,
                minor_units(amount, order.currency),
                source,
            ),
        )

    return RefundReceipt(refund=refund, order=order, replayed=False)
