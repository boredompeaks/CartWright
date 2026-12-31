"""Advance a shipment's order to the lifecycle its parcels imply.

This is a reader of ``orders.state`` rather than a second machine, so a
shipment event cannot force a move the order machine refuses; the caller is
``ShipmentAdmin.save_model``, inside the transaction that commits parcel,
event and order together.
"""

import logging
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from cart.services import consume_sold_lines
from common.models import AuditEvent
from orders.events import notify_transition
from orders.inventory import coupon_committed_uses, lock_product_rows
from orders.models import Coupon, Order, OrderItem, OrderStatusEvent
from orders.state import (
    ADMIN_FULFILMENT_NEXT,
    PAYMENT_METHOD_COD,
    TRIGGER_ADMIN_CHANGE_FORM,
    fulfilment_for_parcels,
    max_fulfilment,
    payment_transition_allowed,
    precondition_failures,
    transition_allowed,
)
from products.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
)

from .models import Shipment, ShipmentEvent, ShippingProvider
from .parcel import build_parcel
from .provider import (
    CodAmountMismatch,
    ShippingProviderRefused,
    ShippingProviderUnavailable,
    get_adapter_for_code,
    validate_cod_collectable,
)

logger = logging.getLogger("shipping.lifecycle")

# label_created and exception are deliberately absent: neither is a lifecycle
# move the order machine can express.
ORDER_STATUS_FOR_SHIPMENT = {
    Shipment.Status.DISPATCHED: "shipped",
    Shipment.Status.IN_TRANSIT: "shipped",
    Shipment.Status.DELIVERED: "delivered",
}

# Derived from the map above so the completeness gate cannot drift from it.
ORDER_DELIVERED = ORDER_STATUS_FOR_SHIPMENT[Shipment.Status.DELIVERED]


@dataclass(frozen=True)
class OrderSyncResult:
    """What :func:`sync_order_status` did, and - when it did nothing - why.

    Both fields are ``None`` when the parcel implies no move or the order is
    already there, so callers can tell "nothing to do" from "refused"; the
    reason is built beside the gates that produced it.
    """

    moved_to: str | None = None
    refusal: str | None = None


def _parcel_statuses(order_id):
    """Every parcel status for ``order_id``, in one read.

    The order's parcels are the authority for both gates that need them
    (delivery completeness and the fulfilment aggregate), so they share one
    query; the caller's ``select_for_update`` on the Order serialises
    siblings.
    """
    return list(
        Shipment.objects.filter(order_id=order_id).values_list("status", flat=True)
    )


def _every_parcel_delivered(statuses):
    """Whether there are parcels and every one of them has arrived."""
    return bool(statuses) and all(
        status == Shipment.Status.DELIVERED for status in statuses
    )


def _write_fulfilment(order, fulfilment):
    """Persist a fulfilment-only move: a parcel aggregate crossed a line.

    No status change happened, so no ``OrderStatusEvent`` is written; the
    timestamp columns stay status-driven (``fulfilled_at`` is stamped by the
    status save, not here - flagged as a follow-up on #66).
    """
    if fulfilment == order.fulfilment_status:
        return
    order.fulfilment_status = fulfilment
    order.save(update_fields=["fulfilment_status", "updated_at"])


def sync_order_status(shipment, *, actor=None, delivered_follows=False):
    """Mirror ``shipment``'s status onto its order where the machine allows it.

    A carrier scan (no ``actor``) on a COD order also takes the steps staff had
    not taken yet, which the shipped check allows only while cash is owed. ``delivered_follows`` says this scan is followed
    by a delivered one in the same transaction.

    Refusals are non-fatal and name the rule that held; "delivered" is gated on
    every parcel having arrived, and the order is locked and compared to the
    live status so replays write no second ``OrderStatusEvent``.

    The fulfilment dimension is the PARCEL aggregate (#66 slice 4), never the
    legacy status mapping: a split order is partially fulfilled while only
    some parcels have left and fulfilled once every parcel has, merged with
    the stored value so no parcel event can regress it.
    """
    target = ORDER_STATUS_FOR_SHIPMENT.get(shipment.status)
    if target is None:
        return OrderSyncResult()

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=shipment.order_id)
        parcel_statuses = _parcel_statuses(order.pk)
        fulfilment = max_fulfilment(
            order.fulfilment_status, fulfilment_for_parcels(parcel_statuses)
        )
        if order.status == target:
            # The status is already there, but a SIBLING parcel may have just
            # crossed the dispatch line: the aggregate still moves, and - no
            # status change - no second OrderStatusEvent is written.
            _write_fulfilment(order, fulfilment)
            return OrderSyncResult()
        catching_up = (
            actor is None
            and order.payment_method == PAYMENT_METHOD_COD
            and order.status in ("pending", "confirmed")
        )
        steps = _steps_to(order.status, target) if catching_up else [target]
        if not catching_up and not transition_allowed(order.status, target):
            return OrderSyncResult(
                refusal=f"{order.status} -> {target} is not a legal transition"
            )
        failures = [
            reason for step in steps for reason in precondition_failures(order, step)
        ]
        if failures:
            return OrderSyncResult(refusal="; ".join(failures))
        waiting = steps[-1] == ORDER_DELIVERED and not _every_parcel_delivered(
            parcel_statuses
        )
        if waiting:
            steps = steps[:-1]
        # A catch-up that ends delivered mails only the delivery.
        mail_shipped = not (
            catching_up
            and (target == ORDER_DELIVERED or delivered_follows)
            and not _other_parcels_outstanding(shipment)
        )
        for step in steps:
            _advance_order(
                order,
                step,
                fulfilment,
                shipment,
                actor=actor,
                notify=step != "shipped" or mail_shipped,
            )
        if waiting:
            # The parcel move is a fact even though the order cannot follow
            # (a sibling has not arrived): record the aggregate it completed.
            _write_fulfilment(order, fulfilment)
            return OrderSyncResult(refusal="not every parcel has been delivered")
    return OrderSyncResult(moved_to=target)


def _steps_to(status, target):
    """The statuses after ``status`` up to and including ``target``."""
    steps = []
    while status != target:
        status = ADMIN_FULFILMENT_NEXT[status]
        steps.append(status)
    return steps


def _other_parcels_outstanding(shipment):
    return (
        Shipment.objects.filter(order_id=shipment.order_id)
        .exclude(pk=shipment.pk)
        .exclude(status=Shipment.Status.DELIVERED)
        .exists()
    )


def _advance_order(order, target, fulfilment, shipment, *, actor, notify):
    """One lifecycle step: the row, its status event, audit row and mail."""
    previous = order.status
    order.status = target
    order.fulfilment_status = fulfilment
    # ``updated_at`` must be listed explicitly: ``auto_now`` is skipped on
    # ``update_fields``, and a transition is a write.
    order.save(update_fields=["status", "fulfilment_status", "updated_at"])
    OrderStatusEvent.objects.create(
        order=order,
        from_status=previous,
        to_status=target,
        actor=actor,
        trigger=TRIGGER_ADMIN_CHANGE_FORM,
    )
    # #186: the ops audit page reads AuditEvent only, so a shipment-driven
    # order transition records its event here, inside the transition
    # transaction, exactly once per move.
    staff = getattr(actor, "is_authenticated", False)
    AuditEvent.record(
        {
            "confirmed": "order.fulfilled",
            "shipped": AuditEvent.EventType.ORDER_SHIPPED,
            "delivered": AuditEvent.EventType.ORDER_DELIVERED,
        }[target],
        actor=actor,
        order=order,
        detail={
            "from_status": previous,
            "to_status": target,
            # Carrier poll/webhook scans arrive actorless and must not be
            # attributed to an admin form nobody submitted.
            "trigger": TRIGGER_ADMIN_CHANGE_FORM if staff else "carrier_scan",
            "shipment_id": shipment.pk,
        },
        source=AuditEvent.Source.ADMIN if staff else AuditEvent.Source.SYSTEM,
    )
    if notify:
        notify_transition(order, previous, target)


# Core carrier vocabulary -> this app's shipment vocabulary (the one mapping,
# kept here in the core so adapters never invent shipment statuses). RTO has
# no shipment status of its own, so it lands on EXCEPTION: the order stays
# put, exactly as the current manual EXCEPTION does.
SHIPMENT_STATUS_FOR_CARRIER = {
    "picked_up": Shipment.Status.DISPATCHED,
    "in_transit": Shipment.Status.IN_TRANSIT,
    "out_for_delivery": Shipment.Status.IN_TRANSIT,
    "delivered": Shipment.Status.DELIVERED,
    "rto": Shipment.Status.EXCEPTION,
    "exception": Shipment.Status.EXCEPTION,
}

# Forward-only ranking: a scan at a lower rank than the shipment's current
# status is stale/out-of-order and never moves the parcel (or its order)
# backwards. EXCEPTION strictly outranks IN_TRANSIT (task: PR212-delta1):
# equal rank let a late in_transit scan regress an exception, while ranking
# it above in_transit but below delivered keeps exception-from-in-transit
# and exception-then-delivered both reachable.
SHIPMENT_STATUS_RANK = {
    Shipment.Status.LABEL_CREATED: 0,
    Shipment.Status.DISPATCHED: 1,
    Shipment.Status.IN_TRANSIT: 2,
    Shipment.Status.EXCEPTION: 3,
    Shipment.Status.DELIVERED: 4,
}


# F3 COD money outcomes, applied beside the order sync in the two carrier
# scan writers below: the seam is the scan writers (not sync_order_status)
# because only a carrier scan carries the core status that tells collected
# from refused, and the admin's manual status writes stay untouched.
COD_QC_HOLD_MARKER = "QC hold (COD exception, no auto-restock)"

# task: PR216-delta1 -- multi-parcel COD is not supported: at most one
# collectable parcel per order, so a second booking is refused and a scan
# on pre-existing multi-parcel data parks instead of settling money.
COD_MULTI_PARCEL_MARKER = "COD multi-parcel needs_attention"

# task #237 -- a settling `rto` scan is terminal for its parcel, like
# DELIVERED is: rto and ordinary exception both land on EXCEPTION, so the
# rank guard alone lets a late DELIVERED scan (rank 4 > 3) revive a
# returned parcel (and its order) while COD correctly stays refused. The
# marker rides internal_note (no migration, as the QC/multi-parcel marks
# above) and distinguishes a completed return from a recoverable
# exception, whose redelivery must still collect.
RTO_TERMINAL_MARKER = "RTO terminal (returned undelivered)"


def _cod_collectable_shipments(order_id, exclude_pk=None):
    """Parcels carrying a collectable snapshot (cod_amount set), oldest first."""
    parcels = Shipment.objects.filter(order_id=order_id, cod_amount__isnull=False)
    if exclude_pk is not None:
        parcels = parcels.exclude(pk=exclude_pk)
    return list(parcels.order_by("pk"))


def _is_cod_order(order):
    return order.payment_method == PAYMENT_METHOD_COD or (
        order.payment_status or ""
    ).startswith("cod_")


def _refuse_second_cod_parcel(order, exclude_pk=None):
    """task: PR216-delta1 -- log ERROR and return the parcel to refuse over."""
    if not _is_cod_order(order):
        return None
    existing = _cod_collectable_shipments(order.pk, exclude_pk=exclude_pk)
    if not existing:
        return None
    first = existing[0]
    logger.error(
        "Second COD parcel refused for order %s: parcel %s is already "
        "collectable; multi-parcel COD is not supported",
        order.pk,
        first.tracking_number,
    )
    return first


def _second_cod_error(order, first):
    return CodAmountMismatch(
        f"order {order.pk} already has COD parcel {first.tracking_number}; "
        "second COD parcel refused"
    )


def _park_cod_multi_parcel(order, shipment, carrier_status, collectables):
    """Flag the scanned parcel for staff; money and stock untouched.

    Only the scanned row is written: sibling scans park their own row, and
    writing a sibling the caller may already hold locked would invert the
    lock order (order lock first here, shipment lock first in the writers).
    """
    awbs = ", ".join(parcel.tracking_number for parcel in collectables)
    logger.error(
        "COD order %s has %d collectable parcels (%s); %s scan parked %s, "
        "money untouched",
        order.pk,
        len(collectables),
        awbs,
        carrier_status,
        COD_MULTI_PARCEL_MARKER,
    )
    locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
    if COD_MULTI_PARCEL_MARKER in locked.internal_note:
        return
    line = f"{COD_MULTI_PARCEL_MARKER}: order {order.pk} parcels {awbs}"
    locked.internal_note = "\n".join(
        part for part in (locked.internal_note, line) if part
    )
    locked.save(update_fields=["internal_note", "updated_at"])


def _set_cod_payment_status(order, target):
    """Move a COD order's payment dimension along a declared FSM edge."""
    if order.payment_status == target:
        return
    if not payment_transition_allowed(order.payment_status, target):
        return
    order.payment_status = target
    order.save(update_fields=["payment_status", "updated_at"])


def _restock_cod_rto_intact(shipment, order):
    """Return RTO units to stock exactly once per shipment.

    Only units the ledger shows actually sold (a SALE movement for this
    order) come back: COD dispatch deducts through that same sale ledger
    where it happened, and adding back units never deducted would invent
    stock. The deterministic note is the idempotency key a webhook or poll
    replay probes before any second adjustment.
    """
    note = f"cod-rto:{shipment.tracking_number}"
    if StockMovement.objects.filter(
        order=order, reason=StockMovement.Reason.RETURNED, note=note
    ).exists():
        return
    sale_groups: dict[tuple[int, int | None], int] = {}
    for movement in StockMovement.objects.filter(
        order=order, reason=StockMovement.Reason.SALE
    ).order_by("pk"):
        key = (movement.product_id, movement.variant_id)
        sale_groups[key] = sale_groups.get(key, 0) + (-movement.delta)
    for (product_id, variant_id), quantity in sorted(
        sale_groups.items(), key=lambda item: (item[0][0], item[0][1] or 0)
    ):
        if quantity <= 0:
            continue
        variant = (
            ProductVariant.objects.filter(pk=variant_id).first()
            if variant_id is not None
            else None
        )
        Product.objects.get(pk=product_id).adjust_stock(
            None,
            quantity,
            StockMovement.Reason.RETURNED,
            note,
            variant=variant,
            order=order,
        )


def _flag_cod_qc_hold(shipment):
    """Mark an exception parcel for manual QC on its existing note field."""
    locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
    if COD_QC_HOLD_MARKER in locked.internal_note:
        return
    locked.internal_note = "\n".join(
        part for part in (locked.internal_note, COD_QC_HOLD_MARKER) if part
    )
    locked.save(update_fields=["internal_note", "updated_at"])


def _flag_rto_terminal(shipment):
    """Mark a returned parcel terminal for delivery, exactly once.

    Written beside the COD outcome for every settling `rto` scan --
    prepaid parcels included -- because the return is terminal for the
    parcel whatever its money path. The caller's instance is synced so a
    poll walk that keeps scanning sees the mark it just wrote.
    """
    locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
    if RTO_TERMINAL_MARKER not in locked.internal_note:
        locked.internal_note = "\n".join(
            part for part in (locked.internal_note, RTO_TERMINAL_MARKER) if part
        )
        locked.save(update_fields=["internal_note", "updated_at"])
    shipment.internal_note = locked.internal_note


def _rto_terminal(shipment):
    """Whether ``shipment`` has completed a return and must never deliver.

    The marker is the authority; a collectable COD parcel whose order is
    already `cod_refused` is the same fact recorded before the marker
    existed, so pre-existing refusals stay terminal. Scoped to the
    collectable parcel: a sibling's refusal never terminalises this one.
    """
    note = (
        Shipment.objects.filter(pk=shipment.pk)
        .values_list("internal_note", flat=True)
        .first()
        or ""
    )
    if RTO_TERMINAL_MARKER in note:
        return True
    if shipment.cod_amount is None:
        return False
    return Order.objects.filter(
        pk=shipment.order_id, payment_status="cod_refused"
    ).exists()


def _sole_variant_id(product_id):
    """The variant ``adjust_stock`` picks when none is named, else None."""
    ids = list(
        ProductVariant.objects.filter(product_id=product_id).values_list(
            "pk", flat=True
        )[:2]
    )
    return ids[0] if len(ids) == 1 else None


def _decrement_cod_sale_stock(
    order,
    shipment,
    *,
    actor=None,
    reason=StockMovement.Reason.SALE,
    prefix="cod-sale",
):
    """Take the order's units off stock, once per shipment (note-probed).

    ``commit_order_sale`` is not used: its refusals would roll back a scan that
    already happened at the door. A stock refusal is logged and the scan
    stands; database errors propagate so the whole scan rolls back and is
    retried. Returns the names of the lines whose stock could not be taken.
    """
    # Staff can deliver an order that has no parcel.
    reference = shipment.tracking_number if shipment else f"order-{order.pk}"
    note = f"{prefix}:{reference}"
    short: list[str] = []
    names: dict[tuple[int, int | None], str] = {}
    groups: dict[tuple[int, int | None], int] = {}
    for item in order.items.all().order_by("pk"):
        if item.product_id is None:
            # The product was deleted after dispatch (OrderItem.product is
            # SET_NULL): its units cannot be ledgered, and a None key must
            # never reach the sort against numeric product ids.
            logger.warning(
                "COD collection decrement skipped deleted-product line "
                "item %s on order %s (%s)",
                item.pk,
                order.pk,
                reference,
            )
            continue
        # Keyed on the variant the movement will record, so lines that land on
        # one variant merge and a replay recognises its own movement.
        variant_id = item.variant_id or _sole_variant_id(item.product_id)
        key = (item.product_id, variant_id)
        groups[key] = groups.get(key, 0) + item.quantity
        names[key] = item.product_name
    # A short group is skipped on its own; later groups still decrement.
    for (product_id, variant_id), quantity in sorted(
        groups.items(), key=lambda item: (item[0][0], item[0][1] or 0)
    ):
        # An unkeyed movement predates the product's variant row, or lost it.
        if StockMovement.objects.filter(
            Q(variant_id=variant_id) | Q(variant_id__isnull=True),
            order=order,
            reason=reason,
            note=note,
            product_id=product_id,
        ).exists():
            continue
        variant = (
            ProductVariant.objects.filter(pk=variant_id).first()
            if variant_id is not None
            else None
        )
        try:
            Product.objects.get(pk=product_id).adjust_stock(
                actor,
                -quantity,
                reason,
                note,
                variant=variant,
                order=order,
            )
        except ValueError:
            logger.exception(
                "COD stock decrement failed for order %s "
                "(shipment %s, product %s variant %s); the scan stands, "
                "stock needs review",
                order.pk,
                reference,
                product_id,
                variant_id,
            )
            short.append(names[(product_id, variant_id)])
    return short


def _end_cod_holds(order, status):
    """The order's stock story is over: stop its holds narrowing availability."""
    order.stock_reservations.filter(status=StockReservation.Status.ACTIVE).update(
        status=status
    )


def _record_cod_collection_side_effects(order, shipment, actor):
    """The sale-commit bookkeeping collection owes and capture normally pays.

    ``commit_order_sale`` cannot run here: its stock/coupon refusals would roll
    back a scan that already happened at the door. Runs only on the
    cod_pending->cod_collected transition, so replays cannot repeat it.
    """
    consume_sold_lines(order)
    short = _decrement_cod_sale_stock(order, shipment, actor=actor)
    _end_cod_holds(order, StockReservation.Status.CONVERTED)
    if order.coupon_id is not None:
        coupon = Coupon.objects.select_for_update().get(pk=order.coupon_id)
        # Money never blocks on the coupon: an admitted order counts even after
        # the window closed, and one past the limit is marked capped instead of
        # counted, so raising the limit cannot re-issue its slot.
        committed = coupon_committed_uses(coupon)
        if coupon.usage_limit is None or committed < coupon.usage_limit:
            coupon.used_count += 1
            coupon.save(update_fields=["used_count"])
        else:
            if order.coupon_capped_at is None:
                order.coupon_capped_at = timezone.now()
                order.save(update_fields=["coupon_capped_at", "updated_at"])
            logger.error(
                "COD collection for order %s redeemed coupon %s beyond "
                "its limit; effective uses now %s of %s (used_count %s, "
                "redemption recorded capped) (operator review)",
                order.pk,
                coupon.code,
                committed + 1,
                coupon.usage_limit,
                coupon.used_count,
            )
    return short


# Shown wherever staff can mark a delivery by hand.
COD_DELIVERY_NOTE = (
    "Marking a cash-on-delivery order delivered records the cash as received "
    "and takes the units off stock."
)


def lock_for_cod_delivery(orders):
    """Lock what collecting ``orders`` writes, in one pass over all of them.

    The caller holds every order lock. Taking the rows order by order would
    invert the canonical lock order between two multi-order writers.
    """
    due = [order for order in orders if order.payment_status == "cod_pending"]
    if not due:
        return
    lock_product_rows(list(OrderItem.objects.filter(order__in=due)))
    coupon_ids = {order.coupon_id for order in due if order.coupon_id}
    list(Coupon.objects.select_for_update().filter(pk__in=coupon_ids).order_by("pk"))


def collect_cod_on_delivery(order, *, actor=None, shipment=None):
    """Record the cash of a delivered COD order as received, exactly once.

    The caller holds the order lock and passes the row read under it. Returns
    the names of lines whose stock could not be taken.
    """
    if order.payment_status != "cod_pending":
        return []
    lock_for_cod_delivery([order])
    _set_cod_payment_status(order, "cod_collected")
    return _record_cod_collection_side_effects(order, shipment, actor)


def collect_cod_for_parcel(shipment, *, actor):
    """A parcel marked delivered by staff settles as a delivered scan would.

    Runs before the order sync: an order already delivered is left as it is.
    """
    order = Order.objects.select_for_update().get(pk=shipment.order_id)
    if order.status == "delivered":
        return []
    return _apply_cod_scan_outcome(shipment, "delivered", actor=actor) or []


def cod_parcel_was_parked(shipment):
    """Whether this parcel's cash was left unrecorded as one of several."""
    return Shipment.objects.filter(
        pk=shipment.pk, internal_note__contains=COD_MULTI_PARCEL_MARKER
    ).exists()


def collect_cod_for_delivered_order(order_id, *, actor):
    """Settle an order that staff's last parcel has just delivered.

    Several cash parcels are left unrecorded, as a courier scan leaves them.
    """
    order = Order.objects.select_for_update().get(pk=order_id)
    if len(_cod_collectable_shipments(order.pk)) > 1:
        return []
    return collect_cod_on_delivery(order, actor=actor)


def returned_parcel_refusal(shipment):
    """Why staff may not mark ``shipment`` delivered after a return, or None.

    The caller holds the parcel lock, so a return scan cannot slip past.
    """
    if not _rto_terminal(shipment):
        return None
    return (
        "This parcel was returned undelivered, so it cannot be marked delivered. "
        "To send the goods again, place a new order."
    )


def cod_delivery_refusal(order):
    """Why staff may not yet mark a parcel of ``order`` delivered, or None.

    The order could not follow to delivered, so the cash would be recorded on an
    order that never closes. A cancelled order collects nothing.
    """
    if (
        order.payment_method == PAYMENT_METHOD_COD
        and order.payment_status == "cod_pending"
        and order.status != "cancelled"
        and not transition_allowed(order.status, ORDER_DELIVERED)
    ):
        return (
            "Cash on delivery: confirm the order and mark it shipped before "
            "marking a parcel delivered."
        )
    return None


def cod_stock_warning(order_id, names):
    return (
        f"Order #{order_id}: cash recorded, but stock was not taken for "
        f"{', '.join(names)}. Count the shelf and adjust stock."
    )


def _apply_cod_scan_outcome(shipment, carrier_status, *, actor=None):
    """COD money follows the carrier word, honestly and recoverably.

    Delivered collects (the carrier took the cash on that scan, whatever
    the fulfilment sync decided). RTO refuses and restocks intact units -
    unless an earlier exception flagged the parcel QC, in which case the
    returning goods are for manual inspection, never auto-restock.
    Exception alone moves no money: F1 ranks it recoverable (a failed
    attempt can redeliver and collect), so it only raises the QC flag.
    Prepaid orders are untouched.

    The RTO terminal mark is written first, before every COD early return
    below: cancelling, parking or prepaying a parcel does not un-return
    it, and the scan writers consult the mark before any later scan.
    """
    if carrier_status == "rto":
        _flag_rto_terminal(shipment)
    order = Order.objects.select_for_update().get(pk=shipment.order_id)
    if order.payment_method != PAYMENT_METHOD_COD:
        return
    if order.status == "cancelled":
        # A cancelled order never settles money, whatever its parcels do:
        # a booking cancelled too late can still be delivered by the
        # carrier, and collecting against a cancelled sale would be a lie.
        return
    # Split orders settle only on the parcel that carries the collection:
    # a cod_amount=None parcel of a multi-parcel order never moves COD
    # money (single-parcel/manual parcels keep the settled-by-scan rule).
    if shipment.cod_amount is None and (
        Shipment.objects.filter(order_id=order.pk).count() > 1
    ):
        return
    # task: PR216-delta1 -- 2+ collectable parcels: park, never settle cash
    # on a guess (an RTO would poison a later collection and vice versa).
    if carrier_status in ("delivered", "rto") and shipment.cod_amount is not None:
        collectables = _cod_collectable_shipments(order.pk)
        if len(collectables) > 1:
            _park_cod_multi_parcel(order, shipment, carrier_status, collectables)
            return
    if carrier_status == "delivered":
        # The scan writers sync first: an order still unshipped failed the
        # shipped checks, and cash recorded on it could never be closed.
        if order.status not in ("shipped", "delivered"):
            return
        short = collect_cod_on_delivery(order, actor=actor, shipment=shipment)
        if short and actor is None:
            # No staff member is watching a scan to be warned.
            AuditEvent.record(
                "order.stock_not_taken",
                order=order,
                detail={"stock_not_taken": short, "shipment_id": shipment.pk},
            )
        return short
    if carrier_status == "exception":
        _flag_cod_qc_hold(shipment)
        return
    if carrier_status != "rto":
        return
    lock_for_cod_delivery([order])
    _set_cod_payment_status(order, "cod_refused")
    if order.payment_status != "cod_refused":
        return
    note = (
        Shipment.objects.filter(pk=shipment.pk)
        .values_list("internal_note", flat=True)
        .first()
        or ""
    )
    if COD_QC_HOLD_MARKER not in note:
        _restock_cod_rto_intact(shipment, order)
        _end_cod_holds(order, StockReservation.Status.RELEASED)
    else:
        # Goods awaiting inspection leave sellable stock; staff add back what
        # passes with a stock adjustment.
        if not StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.SALE
        ).exists():
            _decrement_cod_sale_stock(
                order, shipment, reason=StockMovement.Reason.CORRECTION, prefix="cod-qc"
            )
        _end_cod_holds(order, StockReservation.Status.CONVERTED)


def _provider_row_for_adapter(adapter):
    """The active ``ShippingProvider`` row an adapter books under, or None."""
    code = getattr(adapter, "code", None)
    if not code:
        return None
    return ShippingProvider.objects.filter(code=code, is_active=True).first()


def book_shipment(order, adapter):
    """Book ``order`` through ``adapter`` and file the shipment it mints.

    The core writer for adapter bookings: parcel from the order's lines,
    COD collectable bound to the order total when the parcel carries one,
    and a ``label_created`` shipment + event in the same transaction -- the
    admin's write shape, so tracking and order sync read one trail. Booking
    is idempotent per order: a shipment already filed under the returned AWB
    for this order is returned, never duplicated.
    """
    provider = _provider_row_for_adapter(adapter)
    if provider is None:
        raise LookupError(
            f"no active ShippingProvider row for adapter code "
            f"{getattr(adapter, 'code', None)!r}"
        )
    parcel = build_parcel(order)
    if parcel.cod_amount is not None:
        validate_cod_collectable(order, parcel.cod_amount)
    # task: PR216-delta1 -- refuse before the carrier mints a second AWB.
    first_cod = _refuse_second_cod_parcel(order)
    if first_cod is not None:
        raise _second_cod_error(order, first_cod)
    record = adapter.book_shipment(order=order, parcel=parcel)
    if not record.awb:
        raise ValueError("adapter returned a booking with no AWB")
    with transaction.atomic():
        existing = Shipment.objects.filter(
            order=order, tracking_number=record.awb
        ).first()
        if existing is not None:
            return existing
        # task: PR216-delta1 -- re-check under the write lock (booking race).
        first_cod = _refuse_second_cod_parcel(order)
        if first_cod is not None:
            raise _second_cod_error(order, first_cod)
        # Provider.name (100) can exceed Shipment.carrier (60): file the
        # display name at the column's own width so a valid provider books.
        carrier_width = Shipment._meta.get_field("carrier").max_length
        shipment = Shipment.objects.create(
            order=order,
            tracking_number=record.awb,
            carrier=provider.name[:carrier_width],
            provider=provider,
            status=Shipment.Status.LABEL_CREATED,
            provider_order_id=record.provider_order_id,
            label_url=record.label_url,
            cod_amount=parcel.cod_amount,
        )
        ShipmentEvent.objects.create(
            shipment=shipment,
            from_status=None,
            to_status=Shipment.Status.LABEL_CREATED,
            actor=None,
        )
    return shipment


def sync_shipment_tracking(shipment, adapter):
    """Append ``adapter``'s scans for ``shipment``, then sync its order.

    Forward-only and deduplicated by construction: events are append-only and
    carry no carrier id, so a scan is recorded only when it moves the parcel
    to a status it has not reached (same status, or a lower rank, is a
    replay/out-of-order scan and writes nothing). A delivered parcel is
    terminal, and so is a returned one (task #237). The order itself moves
    only through :func:`sync_order_status`.
    Returns the events this sync appended.
    """
    scans = adapter.fetch_tracking(shipment.tracking_number)
    delivering = any(scan.status == "delivered" for scan in scans)
    appended = []
    with transaction.atomic():
        locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
        for scan in scans:
            if locked.status == Shipment.Status.DELIVERED:
                break
            # task #237 -- the RTO twin of the delivered terminal above:
            # scans after a completed return change nothing (a stale
            # delivered scan would otherwise outrank EXCEPTION and revive
            # the parcel). The walk continues past the ignored scan, as
            # it does past duplicates and stale scans.
            if locked.status == Shipment.Status.EXCEPTION and _rto_terminal(locked):
                if scan.status == "delivered":
                    logger.warning(
                        "Delivered scan after RTO terminal ignored for "
                        "shipment %s; parcel remains returned",
                        locked.tracking_number,
                    )
                continue
            target = SHIPMENT_STATUS_FOR_CARRIER[scan.status]
            if target == locked.status:
                # A parcel staff already marked EXCEPTION still owes its
                # carrier outcome: rto/exception scans apply COD money even
                # though no shipment event is appended (all outcome helpers
                # are replay-guarded, so a true replay is a no-op).
                if scan.status in ("rto", "exception"):
                    _apply_cod_scan_outcome(locked, scan.status)
                continue
            if SHIPMENT_STATUS_RANK[target] < SHIPMENT_STATUS_RANK[locked.status]:
                continue
            # Poll mirror of the webhook's stepwise guard: a delivered
            # scan arriving before any transit step walks the order
            # confirmed -> shipped -> delivered instead of stranding a
            # delivered parcel (and, for COD, collected cash) on a
            # confirmed order the machine cannot advance past shipped.
            if (
                target == Shipment.Status.DELIVERED
                and SHIPMENT_STATUS_RANK[locked.status]
                < SHIPMENT_STATUS_RANK[Shipment.Status.IN_TRANSIT]
            ):
                appended.append(
                    _apply_scan_step(
                        locked, Shipment.Status.IN_TRANSIT, delivered_follows=True
                    )
                )
                shipment.status = locked.status
            previous = locked.status
            locked.status = target
            locked.save(update_fields=["status", "updated_at"])
            appended.append(
                ShipmentEvent.objects.create(
                    shipment=locked,
                    from_status=previous,
                    to_status=target,
                    actor=None,
                )
            )
            shipment.status = locked.status
            # Stepwise, like the admin: the order machine walks
            # confirmed -> shipped -> delivered, so each appended scan
            # syncs before the next one lands.
            sync_order_status(shipment, delivered_follows=delivering)
            _apply_cod_scan_outcome(locked, scan.status)
        shipment.status = locked.status
    return appended


def append_carrier_scan(shipment, scan):
    """Record one carrier scan (the webhook path) and sync its order.

    The single-scan twin of :func:`sync_shipment_tracking`'s gates:
    forward-only by rank, a replay (same or lower status) writes nothing,
    and a delivered parcel is terminal -- as is a returned one (task
    #237). Returns the event written, or None when the scan changed
    nothing.
    """
    with transaction.atomic():
        locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
        if locked.status == Shipment.Status.DELIVERED:
            return None
        # task #237 -- the RTO twin of the delivered terminal above: a
        # completed return is terminal, so no later scan (delivered above
        # all, whose rank would otherwise revive the parcel) moves it.
        if locked.status == Shipment.Status.EXCEPTION and _rto_terminal(locked):
            if scan.status == "delivered":
                logger.warning(
                    "Delivered scan after RTO terminal ignored for "
                    "shipment %s; parcel remains returned",
                    locked.tracking_number,
                )
            return None
        target = SHIPMENT_STATUS_FOR_CARRIER[scan.status]
        if target == locked.status:
            # Same already-EXCEPTION rule as the polling writer: the
            # carrier outcome still applies to COD money (replay-guarded).
            if scan.status in ("rto", "exception"):
                _apply_cod_scan_outcome(locked, scan.status)
            return None
        if SHIPMENT_STATUS_RANK[target] < SHIPMENT_STATUS_RANK[locked.status]:
            return None
        # Webhook-only stepwise guard (Devin delta): a delivered scan as
        # the FIRST recorded scan would strand the order at confirmed --
        # the machine refuses that jump, polls skip delivered parcels,
        # and the admin path deliberately keeps the refusal (F1 pins).
        # The webhook path instead records the in-transit step first,
        # exactly as a carrier scan sequence would have arrived.
        if (
            target == Shipment.Status.DELIVERED
            and SHIPMENT_STATUS_RANK[locked.status]
            < SHIPMENT_STATUS_RANK[Shipment.Status.IN_TRANSIT]
        ):
            _apply_scan_step(locked, Shipment.Status.IN_TRANSIT, delivered_follows=True)
        event = _apply_scan_step(locked, target)
        shipment.status = locked.status
        _apply_cod_scan_outcome(locked, scan.status)
        return event


def _apply_scan_step(locked, target, *, delivered_follows=False):
    """Move one locked shipment to ``target``: status, event, order sync."""
    previous = locked.status
    locked.status = target
    locked.save(update_fields=["status", "updated_at"])
    event = ShipmentEvent.objects.create(
        shipment=locked,
        from_status=previous,
        to_status=target,
        actor=None,
    )
    sync_order_status(locked, delivered_follows=delivered_follows)
    return event


def cancel_shipment_booking(shipment):
    """Cancel ``shipment`` through its provider's adapter, best-effort.

    Called by the order-cancel writers after their own transaction
    commits: a carrier refusal or outage is logged loudly and never
    rolls the order cancellation back. Returns whether the carrier
    confirmed the cancellation. A not-yet-booked intent has no AWB to
    cancel: the booking worker sees the cancelled order and skips it.
    """
    if is_booking_intent(shipment):
        logger.warning(
            "Shipment %s is a queued booking intent (no AWB yet); "
            "carrier cancellation skipped, worker will stand down",
            shipment.pk,
        )
        return False
    adapter = None
    if shipment.provider_id:
        adapter = get_adapter_for_code(shipment.provider.code)
    if adapter is None:
        logger.warning(
            "No enabled shipping adapter for shipment %s (provider %r); "
            "carrier cancellation skipped",
            shipment.tracking_number,
            shipment.provider.code if shipment.provider_id else None,
        )
        return False
    try:
        return bool(adapter.cancel_shipment(shipment.tracking_number))
    except Exception:
        logger.exception(
            "Carrier cancellation failed for shipment %s; order cancel stands",
            shipment.tracking_number,
        )
        return False


# Marker on an intent shipment's staff note while its carrier booking is
# queued with the worker (F2 durable booking): the hook persists intent
# only -- synchronously and cheaply -- and the Celery task books.
BOOKING_QUEUED_NOTE = "booking queued"

# task: PR215-delta1 -- claim state rides internal_note (no migration): the
# worker CASes queued -> in-progress:<code> BEFORE any carrier call, so a
# second worker (or a retry after an ambiguous outcome) can never re-book.
BOOKING_IN_PROGRESS_PREFIX = "booking in progress:"
BOOKING_NEEDS_ATTENTION_PREFIX = "booking needs_attention:"


def _booking_in_progress_note(code):
    return f"{BOOKING_IN_PROGRESS_PREFIX}{code}"


def _parse_booking_note(note):
    """(state, code, staff_text) of a booking note; state None if no marker.

    task: PR215-delta2 -- the first marker line wins; every other line is
    staff text that claim/heal transitions must preserve, never exact-match.
    PR215-delta3 limit: erasing a needs_attention marker is indistinguishable
    from a staff note without a marker column.
    """
    lines = (note or "").splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        suffix = ""
        if stripped == BOOKING_QUEUED_NOTE or stripped.startswith(
            BOOKING_QUEUED_NOTE + " "
        ):
            state, code = "queued", None
            suffix = stripped[len(BOOKING_QUEUED_NOTE) :].strip()
        elif stripped.startswith(BOOKING_IN_PROGRESS_PREFIX):
            state = "in_progress"
            parts = stripped[len(BOOKING_IN_PROGRESS_PREFIX) :].split(None, 1)
            code = parts[0] if parts else ""
            suffix = parts[1].strip() if len(parts) > 1 else ""
        elif stripped.startswith(BOOKING_NEEDS_ATTENTION_PREFIX):
            state = "needs_attention"
            rest = stripped[len(BOOKING_NEEDS_ATTENTION_PREFIX) :]
            tokens = rest.partition(":")[0].strip().split()
            code = tokens[0] if tokens else ""
        else:
            continue
        staff_lines = lines[:index] + ([suffix] if suffix else []) + lines[index + 1 :]
        return state, code, "\n".join(staff_lines).strip("\n")
    return None, None, (note or "").strip("\n")


def _booking_note(marker, staff_text):
    return f"{marker}\n{staff_text}" if staff_text else marker


def _fresh_booking_row(pk):
    """Live (note, tracking, provider_order_id) for a booking CAS, or None."""
    return (
        Shipment.objects.filter(pk=pk)
        .values_list("internal_note", "tracking_number", "provider_order_id")
        .first()
    )


def claim_booking_intent(shipment, adapter):
    """CAS the intent queued -> in-progress:<code>; True only for the winner."""
    code = getattr(adapter, "code", None)
    if not code:
        return False
    fresh_row = _fresh_booking_row(shipment.pk)
    if fresh_row is None:
        return False
    fresh, fresh_tracking, fresh_provider_order_id = fresh_row
    # task: PR215-delta3 -- a dead-letter anywhere in the note refuses claim.
    if "booking failed:" in (fresh or ""):
        return False
    state, _state_code, staff = _parse_booking_note(fresh)
    # task: PR215-delta2 -- no marker on a live intent row means staff
    # replaced the note; still queued, their text kept as staff_text. The
    # live shape (not the stale instance) keeps a booked row unclaimable.
    is_intent_row = bool(fresh_tracking and fresh_tracking == fresh_provider_order_id)
    if state != "queued" and not (state is None and is_intent_row):
        return False
    note = _booking_note(_booking_in_progress_note(code), staff)
    # task: PR215-delta3 -- CAS requires live intent shape, so a stale
    # markerless snapshot cannot re-claim a row booked since its read.
    claimed = Shipment.objects.filter(
        pk=shipment.pk, internal_note=fresh, tracking_number=F("provider_order_id")
    ).update(internal_note=note, updated_at=timezone.now())
    if claimed:
        shipment.internal_note = note
    return bool(claimed)


def release_booking_claim(shipment, adapter):
    """CAS in-progress:<code> back to queued after a definitive failure."""
    code = getattr(adapter, "code", None)
    if not code:
        return False
    fresh_row = _fresh_booking_row(shipment.pk)
    if fresh_row is None:
        return False
    fresh, fresh_tracking, fresh_provider_order_id = fresh_row
    state, state_code, staff = _parse_booking_note(fresh)
    if state == "needs_attention" or state == "queued":
        return False
    if state == "in_progress" and state_code != code:
        return False
    # task: PR215-delta2 -- markerless release only on a live intent row.
    if state is None and not (
        fresh_tracking and fresh_tracking == fresh_provider_order_id
    ):
        return False
    note = _booking_note(BOOKING_QUEUED_NOTE, staff)
    released = Shipment.objects.filter(pk=shipment.pk, internal_note=fresh).update(
        internal_note=note, updated_at=timezone.now()
    )
    if released:
        shipment.internal_note = note
    return bool(released)


class BookingClaimLost(Exception):
    """Another worker holds this intent's claim (PR215-delta1): do not book."""


# PR215-delta1: definitive outcomes -- nothing was booked, claim may release.
BOOKING_PERMANENT_ERRORS = (ShippingProviderRefused, CodAmountMismatch, LookupError)


def booking_failure_releases_claim(exc):
    """Whether ``exc`` proves nothing was booked (permanent or transient-def)."""
    if isinstance(exc, BOOKING_PERMANENT_ERRORS):
        return True
    return isinstance(exc, ShippingProviderUnavailable) and not getattr(
        exc, "ambiguous", True
    )


def mark_booking_needs_attention(shipment, adapter, error):
    """CAS in-progress:<code> to needs_attention: never blindly re-created."""
    code = getattr(adapter, "code", None) or "unknown"
    fresh_row = _fresh_booking_row(shipment.pk)
    if fresh_row is None:
        return False
    fresh, fresh_tracking, fresh_provider_order_id = fresh_row
    state, state_code, staff = _parse_booking_note(fresh)
    # task: PR215-delta2 -- a staff-replaced note (no marker) still parks,
    # with their text preserved; a live marker must be ours or in-progress.
    if state == "needs_attention" or state == "queued":
        return False
    if state == "in_progress" and state_code != code:
        return False
    if state is None and not (
        fresh_tracking and fresh_tracking == fresh_provider_order_id
    ):
        return False
    marker = (
        f"{BOOKING_NEEDS_ATTENTION_PREFIX}{code}: {type(error).__name__}: {error}"
    )[:300]
    note = _booking_note(marker, staff)
    marked = Shipment.objects.filter(pk=shipment.pk, internal_note=fresh).update(
        internal_note=note, updated_at=timezone.now()
    )
    if marked:
        shipment.internal_note = note
    return bool(marked)


def booking_client_ref(adapter, order):
    """The deterministic per-carrier client reference for one order.

    Sent as the carrier order_id on create and stored as the intent's
    ``provider_order_id`` (and placeholder ``tracking_number`` until the
    AWB lands), so a retried booking re-presents the SAME idempotency key.
    """
    return f"{getattr(adapter, 'code', None)}-{order.pk}"


def is_booking_intent(shipment):
    """Whether ``shipment`` is a not-yet-booked intent (placeholder AWB)."""
    return bool(
        shipment.provider_order_id
        and shipment.tracking_number == shipment.provider_order_id
    )


def create_booking_intent(order, adapter, provider):
    """Persist the booking intent; return ``(shipment, created)`` (PR215-delta1).

    DB-only (no carrier call): a ``label_created`` shipment whose
    ``tracking_number``/``provider_order_id`` carry the deterministic
    client ref until the worker lands the real AWB, the COD snapshot from
    the F1 parcel builder, and the queued marker. An existing intent OR
    an already-booked parcel under this provider returns ``created=False``
    (the hook enqueues only on creation, so a duplicate emit after a
    successful booking can never mint a second intent/AWB).
    """
    ref = booking_client_ref(adapter, order)
    existing = (
        Shipment.objects.filter(order=order, provider=provider)
        .filter(Q(tracking_number=ref) | Q(provider_order_id=ref))
        .first()
    )
    if existing is None:
        # Already booked under this provider (AWB landed, ref overwritten).
        existing = Shipment.objects.filter(order=order, provider=provider).first()
    if existing is not None:
        return existing, False
    parcel = build_parcel(order)
    # task: PR216-delta1 -- no second collectable intent; the hook enqueues
    # only on creation, so returning the live parcel books nothing new.
    if parcel.cod_amount is not None:
        first_cod = _refuse_second_cod_parcel(order)
        if first_cod is not None:
            return first_cod, False
    carrier_width = Shipment._meta.get_field("carrier").max_length
    try:
        with transaction.atomic():
            shipment = Shipment.objects.create(
                order=order,
                tracking_number=ref,
                carrier=provider.name[:carrier_width],
                provider=provider,
                status=Shipment.Status.LABEL_CREATED,
                provider_order_id=ref,
                cod_amount=parcel.cod_amount,
                internal_note=BOOKING_QUEUED_NOTE,
            )
            ShipmentEvent.objects.create(
                shipment=shipment,
                from_status=None,
                to_status=Shipment.Status.LABEL_CREATED,
                actor=None,
            )
    except IntegrityError:
        # Lost a concurrent-emit race on the unique tracking ref: the winner's
        # intent (or booking) is the one row; never enqueue a second task.
        winner = Shipment.objects.filter(order=order, provider=provider).first()
        return winner, False
    return shipment, True


def book_intent_shipment(shipment, adapter):
    """Book one intent shipment through ``adapter`` and fill its row in place.

    The worker-side twin of :func:`book_shipment`: same parcel/COD binding,
    same provider-row rule, but the shipment already exists (the intent),
    so the returned record fills it -- AWB, winning provider, label --
    instead of minting a second row. The queued marker is consumed.

    task: PR215-delta1 -- claims the intent (CAS, BEFORE any carrier call);
    a lost claim raises :class:`BookingClaimLost` without booking. A
    definitive failure releases the claim; an ambiguous one parks the row
    needs_attention (never blindly re-created by a retry).
    """
    if not claim_booking_intent(shipment, adapter):
        raise BookingClaimLost(f"shipment {shipment.pk} already claimed/parked")
    # task: PR216-delta1 -- a second collectable intent parks needs_attention
    # before any carrier call, instead of minting a second COD AWB.
    first_cod = _refuse_second_cod_parcel(shipment.order, exclude_pk=shipment.pk)
    if first_cod is not None:
        error = _second_cod_error(shipment.order, first_cod)
        mark_booking_needs_attention(shipment, adapter, error)
        raise error
    try:
        provider = _provider_row_for_adapter(adapter)
        if provider is None:
            raise LookupError(
                f"no active ShippingProvider row for adapter code "
                f"{getattr(adapter, 'code', None)!r}"
            )
        order = shipment.order
        parcel = build_parcel(order)
        if parcel.cod_amount is not None:
            validate_cod_collectable(order, parcel.cod_amount)
        record = adapter.book_shipment(order=order, parcel=parcel)
        if not record.awb:
            raise ValueError("adapter returned a booking with no AWB")
    except Exception as exc:
        if booking_failure_releases_claim(exc):
            release_booking_claim(shipment, adapter)
        else:
            mark_booking_needs_attention(shipment, adapter, exc)
        raise
    carrier_width = Shipment._meta.get_field("carrier").max_length
    with transaction.atomic():
        locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
        locked.tracking_number = record.awb
        locked.carrier = provider.name[:carrier_width]
        locked.provider = provider
        locked.provider_order_id = record.provider_order_id
        locked.label_url = record.label_url
        locked.cod_amount = parcel.cod_amount
        # task: PR215-delta2 -- consume only the marker line; staff text stays.
        locked.internal_note = _parse_booking_note(locked.internal_note)[2]
        locked.save(
            update_fields=[
                "tracking_number",
                "carrier",
                "provider",
                "provider_order_id",
                "label_url",
                "cod_amount",
                "internal_note",
                "updated_at",
            ]
        )
        shipment.tracking_number = record.awb
    return shipment
