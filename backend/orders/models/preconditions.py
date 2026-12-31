"""ORM-backed transition preconditions, registered into ``orders.state``.

Importing this module registers them; each returns failure reasons.
"""

from products.models import StockMovement, StockReservation

from ..state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    PAYMENT_METHOD_COD,
    register_transition_preconditions,
)
from .refund import Refund

# The machine stays dependency-free, so the ORM-backed precondition callables
# live here and register into its extension hook at import; each returns a list
# of failure reasons (empty = met).


def _sale_committed(order):
    """Whether a sale was ever committed for ``order``: a CONVERTED hold or a
    SALE stock movement whose order FK is this order. Either is the ledger
    evidence the capture writers leave; a RELEASED hold with no SALE movement
    is a refused sale, not a sold order. The movement note is display only
    and is never read as evidence (#66 slice)."""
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
    # PR162-delta1: pending+captured-money is held by construction (sale
    # writers confirm atomically); past pending, the retained
    # held_for_refund_at stamp is the evidence. Audit detail is display
    # only and is never read here (#66 slice).
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return False
    if order.status == "pending":
        return True
    return order.held_for_refund_at is not None


def _require_not_held_for_refund(order):
    """PR162-delta1: fulfilment starts pending->confirmed, so the held gate
    must refuse there too, not only at shipped (by then the row is confirmed).

    #86/#193 auto-refund: a fully refunded hold leaves the captured-money
    statuses, so `_is_held_for_refund` stops seeing it; the retained held
    stamp plus no-sale evidence still refuses confirmation. Cancellation
    guards keep using `_is_held_for_refund` unchanged.
    """
    if _is_held_for_refund(order):
        return ["payment is held for refund and cannot be fulfilled"]
    if order.held_for_refund_at is not None and not _sale_committed(order):
        return ["payment is held for refund and cannot be fulfilled"]
    return []


def _require_captured_payment(order):
    """Ship only after the money is real: a shipped order whose payment later
    fails is un-reconcilable.

    ``partially_refunded`` is real money too (the Refund row is what
    reconciliation reads) so the remainder may ship; refusing it would strand
    paid-for inventory with no operator route out. COD is paid at/after
    delivery, so it waives the capture and ships on the items check alone.

    A HELD capture (#158) also reads as captured money - captured dimension,
    bound gateway id, ``paid_at`` - but no sale was committed, so the money
    is refund-only: shipping would send goods for a charge that must be
    returned. Rows real capture writers sold carry a SALE movement or a
    CONVERTED hold; legacy captured rows without the bound-id/``paid_at``
    stamp are not the held shape and keep shipping as before.

    F3 replaced the blanket COD waiver: a COD order ships only from the
    honest money state ``cod_pending`` (cash promised, not yet collected),
    so a mislabelled pending/cod_collected/cod_refused COD row fails here
    with a named reason instead of shipping on the method label alone."""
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
    if Refund.covers_total(order):
        return [
            "a refund of the full order amount is paid or with the payment gateway, "
            "so nothing may ship; if the gateway fails the refund, try again"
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


def _require_no_collected_cash(order):
    """The gateway cannot refund cash, so a cancel would keep it on a dead order."""
    if order.payment_status == "cod_collected":
        return ["cash on delivery is already recorded for this order"]
    return []


register_transition_preconditions("confirmed", _require_not_held_for_refund)
register_transition_preconditions(
    "shipped", _require_captured_payment, _require_items_to_ship
)
register_transition_preconditions(
    "cancelled", _require_no_queued_capture, _require_no_collected_cash
)
