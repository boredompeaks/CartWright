"""ORM-backed transition preconditions, registered into ``orders.state``.

Importing this module registers them; each returns failure reasons.
"""

from products.models import StockMovement, StockReservation

from ..state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    PAYMENT_METHOD_COD,
    register_transition_preconditions,
)


def _sale_committed(order):
    """A CONVERTED hold or a SALE stock movement for this order.

    A movement's note is display only and never read as evidence.
    """
    if order.stock_reservations.filter(
        status=StockReservation.Status.CONVERTED
    ).exists():
        return True
    if not order.pk:
        return False
    return StockMovement.objects.filter(
        reason=StockMovement.Reason.SALE, order=order
    ).exists()


def _is_held_for_refund(order):
    # Pending with captured money is held by construction; later, the retained
    # held_for_refund_at stamp is the evidence.
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return False
    if order.status == "pending":
        return True
    return order.held_for_refund_at is not None


def _require_not_held_for_refund(order):
    """Refuse confirming a held order, including one already auto-refunded."""
    if _is_held_for_refund(order):
        return ["payment is held for refund and cannot be fulfilled"]
    if order.held_for_refund_at is not None and not _sale_committed(order):
        return ["payment is held for refund and cannot be fulfilled"]
    return []


def _require_captured_payment(order):
    """Ship only once the money is real.

    COD ships only from ``cod_pending``. ``partially_refunded`` may still ship.
    A held capture (money taken, no sale committed) is refund-only.
    """
    if order.payment_method == PAYMENT_METHOD_COD:
        if order.payment_status != "cod_pending":
            return [
                f"cod payment must be cod_pending to ship (is '{order.payment_status}')"
            ]
        return []
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return [f"payment must be captured (is '{order.payment_status}')"]
    # PR172-merge (#158/#162): held-stamp gate first (cheap, contextual for
    # pending), then evidence gate for stamp-less confirmed held rows.
    if _is_held_for_refund(order):
        return ["payment is held for refund and cannot ship"]
    if (
        order.razorpay_payment_id
        and order.paid_at is not None
        and not _sale_committed(order)
    ):
        return [
            "payment is held for refund: captured but no sale committed for this order"
        ]
    return []


def _require_items_to_ship(order):
    """The order must have fulfilment-ready items - no lines, nothing to ship."""
    if not order.items.exists():
        return ["order has no items to ship"]
    return []


def _require_no_queued_capture(order):
    """A recorded-but-unapplied capture is charged money with no refund path
    yet; cancelling now would strand it (#166). The cancel writers answer 409
    first - this is the save-level backstop for saves that bypass them."""
    if order.has_queued_capture():
        return [
            "a captured payment is queued against this order and has not "
            "been applied yet"
        ]
    return []


register_transition_preconditions("confirmed", _require_not_held_for_refund)
register_transition_preconditions(
    "shipped", _require_captured_payment, _require_items_to_ship
)
register_transition_preconditions("cancelled", _require_no_queued_capture)
