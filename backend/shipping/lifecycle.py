"""Advance a shipment's order to the lifecycle its parcels imply.

This is a reader of ``orders.state`` rather than a second machine, so a
shipment event cannot force a move the order machine refuses; the caller is
``ShipmentAdmin.save_model``, inside the transaction that commits parcel,
event and order together.
"""

import logging
from dataclasses import dataclass

from django.db import transaction

from cart.models import Cart
from orders.events import notify_transition
from orders.inventory import coupon_capture_eligible
from orders.models import Coupon, Order, OrderStatusEvent
from orders.state import (
    PAYMENT_METHOD_COD,
    TRIGGER_ADMIN_CHANGE_FORM,
    fulfilment_for_status,
    payment_transition_allowed,
    precondition_failures,
    transition_allowed,
)
from products.models import ProductVariant, StockMovement, products

from .models import Shipment, ShipmentEvent, ShippingProvider
from .parcel import build_parcel
from .provider import (
    get_adapter_for_code,
    get_shipping_adapters,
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


def _every_parcel_delivered(order_id):
    """Whether ``order_id`` has parcels and every one of them has arrived.

    The order's parcels are the authority, not the row being saved; the
    caller's ``select_for_update`` on the Order serialises siblings reaching
    "delivered".
    """
    statuses = list(
        Shipment.objects.filter(order_id=order_id).values_list("status", flat=True)
    )
    return bool(statuses) and all(
        status == Shipment.Status.DELIVERED for status in statuses
    )


def sync_order_status(shipment, *, actor=None):
    """Mirror ``shipment``'s status onto its order where the machine allows it.

    Refusals are non-fatal and name the rule that held; "delivered" is gated on
    every parcel having arrived, and the order is locked and compared to the
    live status so replays write no second ``OrderStatusEvent``.
    """
    target = ORDER_STATUS_FOR_SHIPMENT.get(shipment.status)
    if target is None:
        return OrderSyncResult()

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=shipment.order_id)
        if order.status == target:
            return OrderSyncResult()
        if not transition_allowed(order.status, target):
            return OrderSyncResult(
                refusal=f"{order.status} -> {target} is not a legal transition"
            )
        failures = precondition_failures(order, target)
        if failures:
            return OrderSyncResult(refusal="; ".join(failures))
        if target == ORDER_DELIVERED and not _every_parcel_delivered(order.pk):
            return OrderSyncResult(refusal="not every parcel has been delivered")

        previous = order.status
        order.status = target
        # The fulfilment dimension rides every legal status change; moving
        # status alone would leave the two out of step.
        order.fulfilment_status = fulfilment_for_status(target)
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
        notify_transition(order, previous, target)
    return OrderSyncResult(moved_to=target)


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
# backwards. EXCEPTION shares IN_TRANSIT's rank so a carrier can report an
# exception from in-transit and recover from it, while never regressing a
# delivered parcel.
SHIPMENT_STATUS_RANK = {
    Shipment.Status.LABEL_CREATED: 0,
    Shipment.Status.DISPATCHED: 1,
    Shipment.Status.IN_TRANSIT: 2,
    Shipment.Status.EXCEPTION: 2,
    Shipment.Status.DELIVERED: 3,
}


# F3 COD money outcomes, applied beside the order sync in the two carrier
# scan writers below: the seam is the scan writers (not sync_order_status)
# because only a carrier scan carries the core status that tells collected
# from refused, and the admin's manual status writes stay untouched.
COD_QC_HOLD_MARKER = "QC hold (COD exception, no auto-restock)"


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
        products.objects.get(pk=product_id).adjust_stock(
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


def _decrement_cod_sale_stock(order, shipment):
    """Decrement sold units at collection, once per shipment (note-probed).

    Mirrors the prepaid sale ledger shape (one SALE row per
    product/variant group) without ``commit_order_sale``: its eligibility
    refusals must never roll back a scan that already happened at the
    door, so a failure here is logged at ERROR and the collection stands.
    The deterministic note is the idempotency key a poll/webhook replay
    probes before any second decrement.
    """
    note = f"cod-sale:{shipment.tracking_number}"
    if StockMovement.objects.filter(
        order=order, reason=StockMovement.Reason.SALE, note=note
    ).exists():
        return
    groups: dict[tuple[int, int | None], int] = {}
    for item in order.items.all().order_by("pk"):
        key = (item.product_id, item.variant_id)
        groups[key] = groups.get(key, 0) + item.quantity
    try:
        for (product_id, variant_id), quantity in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1] or 0)
        ):
            variant = (
                ProductVariant.objects.filter(pk=variant_id).first()
                if variant_id is not None
                else None
            )
            products.objects.get(pk=product_id).adjust_stock(
                None,
                -quantity,
                StockMovement.Reason.SALE,
                note,
                variant=variant,
                order=order,
            )
    except Exception:
        logger.exception(
            "COD collection stock decrement failed for order %s "
            "(shipment %s); collection stands, stock needs review",
            order.pk,
            shipment.tracking_number,
        )


def _record_cod_collection_side_effects(order, shipment):
    """The sale-commit bookkeeping collection owes and capture normally pays.

    ``commit_order_sale`` cannot run here (its stock/coupon eligibility
    refusals would roll back a scan that already happened at the door), so
    collection records the facts that are already true: units sold
    (decremented, logged-not-raised), the coupon slot redeemed, and the
    linked cart's ordered lines consumed. Runs only on the
    cod_pending->cod_collected transition, so replays cannot recount,
    re-empty, or re-decrement.
    """
    _decrement_cod_sale_stock(order, shipment)
    if order.coupon_id is not None:
        coupon = Coupon.objects.select_for_update().get(pk=order.coupon_id)
        # Re-ask prepaid's own eligibility (window + slot) at collection:
        # the checkout hold lapsed days ago, so a slot another order took
        # makes this redemption over-limit. The count still lands (the
        # sale happened - audit truth) but the breach is flagged at ERROR
        # for ops; collection and money never block on it.
        over_limit = not coupon_capture_eligible(coupon, order)
        coupon.used_count += 1
        coupon.save(update_fields=["used_count"])
        if over_limit:
            logger.error(
                "COD collection for order %s redeemed coupon %s beyond "
                "its limit or window; used_count now %s (operator review)",
                order.pk,
                coupon.code,
                coupon.used_count,
            )
    linked_cart = Cart.objects.filter(order=order).first()
    if linked_cart is not None:
        linked_cart.items.all().delete()


def _apply_cod_scan_outcome(shipment, carrier_status):
    """COD money follows the carrier word, honestly and recoverably.

    Delivered collects (the carrier took the cash on that scan, whatever
    the fulfilment sync decided). RTO refuses and restocks intact units -
    unless an earlier exception flagged the parcel QC, in which case the
    returning goods are for manual inspection, never auto-restock.
    Exception alone moves no money: F1 ranks it recoverable (a failed
    attempt can redeliver and collect), so it only raises the QC flag.
    Prepaid orders are untouched.
    """
    order = Order.objects.select_for_update().get(pk=shipment.order_id)
    if order.payment_method != PAYMENT_METHOD_COD:
        return
    if carrier_status == "delivered":
        was_pending = order.payment_status == "cod_pending"
        _set_cod_payment_status(order, "cod_collected")
        if was_pending and order.payment_status == "cod_collected":
            _record_cod_collection_side_effects(order, shipment)
        return
    if carrier_status == "exception":
        _flag_cod_qc_hold(shipment)
        return
    if carrier_status != "rto":
        return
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
    record = adapter.book_shipment(order=order, parcel=parcel)
    if not record.awb:
        raise ValueError("adapter returned a booking with no AWB")
    with transaction.atomic():
        existing = Shipment.objects.filter(
            order=order, tracking_number=record.awb
        ).first()
        if existing is not None:
            return existing
        shipment = Shipment.objects.create(
            order=order,
            tracking_number=record.awb,
            carrier=provider.name,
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
    terminal. The order itself moves only through :func:`sync_order_status`.
    Returns the events this sync appended.
    """
    scans = adapter.fetch_tracking(shipment.tracking_number)
    appended = []
    with transaction.atomic():
        locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
        for scan in scans:
            if locked.status == Shipment.Status.DELIVERED:
                break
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
            sync_order_status(shipment)
            _apply_cod_scan_outcome(locked, scan.status)
        shipment.status = locked.status
    return appended


def append_carrier_scan(shipment, scan):
    """Record one carrier scan (the webhook path) and sync its order.

    The single-scan twin of :func:`sync_shipment_tracking`'s gates:
    forward-only by rank, a replay (same or lower status) writes nothing,
    and a delivered parcel is terminal. Returns the event written, or
    None when the scan changed nothing.
    """
    with transaction.atomic():
        locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
        if locked.status == Shipment.Status.DELIVERED:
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
        previous = locked.status
        locked.status = target
        locked.save(update_fields=["status", "updated_at"])
        event = ShipmentEvent.objects.create(
            shipment=locked,
            from_status=previous,
            to_status=target,
            actor=None,
        )
        shipment.status = locked.status
        sync_order_status(shipment)
        _apply_cod_scan_outcome(locked, scan.status)
        return event


def cancel_shipment_booking(shipment):
    """Cancel ``shipment`` through its provider's adapter, best-effort.

    Called by the order-cancel writers after their own transaction
    commits: a carrier refusal or outage is logged loudly and never
    rolls the order cancellation back. Returns whether the carrier
    confirmed the cancellation.
    """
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


def book_shipment_on_sale_committed(event):
    """Lifecycle hook: book every sale-committed order with its carrier.

    ``order.sale_committed`` fires on-commit after the money-moving sale
    transaction commits (verify + webhook paths share it), so a booking
    failure here can never roll back a captured sale: it is logged at ERROR
    and the order is left untouched for staff. With no adapter enabled this
    is a strict no-op, keeping the default behaviour byte-identical.
    """
    if not event.order_pk:
        return
    adapters = get_shipping_adapters()
    if not adapters:
        return
    order = Order.objects.filter(pk=event.order_pk).first()
    if order is None:
        return
    for adapter in adapters:
        if _provider_row_for_adapter(adapter) is None:
            logger.error(
                "Shipping adapter %r is enabled but no active "
                "ShippingProvider row matches its code; order %s not booked",
                getattr(adapter, "code", None),
                order.pk,
            )
            continue
        try:
            book_shipment(order, adapter)
        except Exception:
            logger.exception(
                "Shipping booking failed for order %s via adapter %r; "
                "order left untouched",
                order.pk,
                getattr(adapter, "code", None),
            )
        return
