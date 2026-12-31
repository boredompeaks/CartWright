"""What the gateway's answer about one refund does to its row.

Only ``processed`` books money, ``failed`` releases it, and every other answer
(``pending``, an unknown word, none at all) keeps the row reserved.
"""

from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import orders.refunds.gateway as gateway
import orders.refunds.settlement as settlement
from common.models import AuditEvent
from ops.alerts import queue_refund_failed

from .._deadlock import with_deadlock_retries
from ..models import Order, Refund
from ._log import logger
from .attribution import record_binds_row
from .errors import RefundGatewayError
from .fsm import transition_refund
from .values import RefundReceipt, Reservation

_FAILABLE_CODES = (
    Refund.FailureCode.RECONCILE_REQUIRED,
    Refund.FailureCode.RESERVATION_EXPIRED,
    Refund.FailureCode.SETTLE_OVERDRAWN,
)


def apply_gateway_status(
    reservation, gateway_refund_id, status, *, request, source, on_settled
):
    """Settle, release or hold ``reservation`` as the gateway's ``status`` says."""
    settle = {
        "reservation": reservation,
        "gateway_refund_id": gateway_refund_id,
        "request": request,
        "source": source,
        "on_settled": on_settled,
    }
    if status == "failed":
        refund = fail_gateway_refund(reservation.refund, gateway_refund_id)
        return RefundReceipt(refund=refund, order=reservation.order, replayed=False)
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=reservation.order.pk)
        row = Refund.objects.select_for_update().get(pk=reservation.refund.pk)
        if row.status == Refund.Status.PROCESSED:
            # A webhook, the sweep or another retry booked it first.
            return RefundReceipt(refund=row, order=order, replayed=True)
        # Booked under another row: a webhook got here before this older answer.
        echo_booked = Refund.objects.filter(
            order=order,
            gateway_refund_id=gateway_refund_id,
            status=Refund.Status.PROCESSED,
        ).exists()
        if status == "processed" or echo_booked:
            return settlement.settle_refund(**settle)
        _hold(row, order, gateway_refund_id)
    return RefundReceipt(refund=row, order=order, replayed=False)


def _hold(row, order, gateway_refund_id):
    """Keep the gateway id on a PENDING row. The caller holds the row lock."""
    first_time = row.gateway_refund_id is None
    held = (
        Refund.objects.filter(pk=row.pk, status=Refund.Status.PENDING)
        .filter(
            Q(gateway_refund_id__isnull=True) | Q(gateway_refund_id=gateway_refund_id)
        )
        .update(
            gateway_refund_id=gateway_refund_id,
            claim_token=None,
            updated_at=timezone.now(),
        )
    )
    row.refresh_from_db()
    if held and first_time:
        AuditEvent.record(
            "payment.refund_pending",
            order=order,
            detail=_detail(row, gateway_refund_id),
        )


def _detail(refund, gateway_refund_id):
    return {
        "refund_id": refund.pk,
        "gateway_refund_id": gateway_refund_id,
        "amount": str(refund.amount),
    }


def fail_gateway_refund(refund, gateway_refund_id):
    """Release a refund the gateway failed and tell staff, both exactly once.

    A row already booked is left as it is: the books are never unwound on the
    gateway's word alone, staff are told instead.
    """

    def _once():
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=refund.order_id)
            row = Refund.objects.select_for_update().get(pk=refund.pk)
            booked = (
                Refund.objects.filter(
                    order=order,
                    gateway_refund_id=gateway_refund_id,
                    status=Refund.Status.PROCESSED,
                )
                .order_by("pk")
                .first()
            )
            if booked is not None:
                logger.critical(
                    "Gateway refund %s is reported failed but refund %s already "
                    "books it as processed; operator review required.",
                    gateway_refund_id,
                    booked.pk,
                )
                queue_refund_failed(booked, gateway_refund_id, booked=True)
                return row
            open_row = row.status == Refund.Status.PENDING or (
                row.status == Refund.Status.FAILED
                and row.failure_code in _FAILABLE_CODES
            )
            if not open_row or row.gateway_refund_id not in (None, gateway_refund_id):
                return row
            transition_refund(
                row,
                Refund.Status.FAILED,
                expected_from=row.status,
                attestation=(
                    "gateway_failed" if row.status == Refund.Status.FAILED else None
                ),
                failure_code=Refund.FailureCode.GATEWAY_FAILED,
                gateway_refund_id=gateway_refund_id,
                reserved_until=None,
                claim_token=None,
            )
            AuditEvent.record(
                "payment.refund_failed",
                order=order,
                detail=_detail(row, gateway_refund_id),
            )
            queue_refund_failed(row, gateway_refund_id, booked=False)
            return row

    return with_deadlock_retries(_once, attempts=3)


def read_gateway_status(refund):
    """What the gateway says about the refund it holds for ``refund``.

    None when it says nothing this store can trust. Raises
    ``RefundGatewayError`` when it cannot be asked.
    """
    order = refund.order
    gateway_refund_id = refund.gateway_refund_id
    try:
        record = gateway.fetch_refund(order.razorpay_payment_id, gateway_refund_id)
    except Exception as exc:
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc
    if record.id != gateway_refund_id:
        return None
    if record.status == "processed" and not record_binds_row(
        record, order, refund, gateway_refund_id
    ):
        return None
    return record.status


def check_gateway_refund(refund, *, source):
    """Ask the gateway about the refund it holds for ``refund`` and apply it.

    Returns ``(receipt, answered)``: ``answered`` is False when the status is
    not one this store understands.
    """
    status = read_gateway_status(refund)
    receipt = apply_gateway_status(
        Reservation(
            refund=refund,
            order=refund.order,
            remaining=refund.order.refundable_remaining,
            replayed=False,
            issued_at_gateway=True,
        ),
        refund.gateway_refund_id,
        status,
        request=SimpleNamespace(user=None),
        source=source,
        on_settled=None,
    )
    return receipt, status in ("pending", "processed", "failed")
