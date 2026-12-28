"""Writes and checks shared by the change form and the bulk status actions."""

from django.utils import timezone

from products.models import StockReservation

from ...events import notify_transition
from ...models import OrderStatusEvent
from ...state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    TRIGGER_ADMIN_BULK_ACTION,
    fulfilment_for_status,
)

NOT_PENDING = "not_pending"
CAPTURE_HELD = "capture_held"
CAPTURE_QUEUED = "capture_queued"


def cancel_blocker(order):
    """Why an unpaid cancel must leave this order alone, or None if it may go."""
    if order.status != "pending":
        return NOT_PENDING
    if order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES:
        return CAPTURE_HELD
    if order.has_queued_capture():
        return CAPTURE_QUEUED
    return None


# Callers run these inside the transaction that persists the transition.
def _append_status_event(order, *, from_status, to_status, actor, trigger):
    return OrderStatusEvent.objects.create(
        order=order,
        from_status=from_status,
        to_status=to_status,
        actor=actor,
        trigger=trigger,
    )


def release_stock_holds(order):
    order.stock_reservations.filter(status=StockReservation.Status.ACTIVE).update(
        status=StockReservation.Status.RELEASED
    )


def apply_bulk_status(order, new_status, *, actor):
    """Move one locked order, with its audit row and side effects."""
    previous_status = order.status
    append_args = {"from_status": previous_status, "to_status": new_status}
    _append_status_event(
        order, **append_args, actor=actor, trigger=TRIGGER_ADMIN_BULK_ACTION
    )
    order.status = new_status
    order.fulfilment_status = fulfilment_for_status(new_status)
    # auto_now columns are only written when listed.
    update_fields = ["status", "fulfilment_status", "updated_at"]
    cancelling = new_status == "cancelled"
    if cancelling:
        order.cancelled_at = order.cancelled_at or timezone.now()
        update_fields.append("cancelled_at")
    order.save(update_fields=update_fields)
    if cancelling:
        release_stock_holds(order)
    notify_transition(order, previous_status, new_status)
