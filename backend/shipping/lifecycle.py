"""Advance a shipment's order to the lifecycle its parcels imply.

This is a reader of ``orders.state`` rather than a second machine, so a
shipment event cannot force a move the order machine refuses; the caller is
``ShipmentAdmin.save_model``, inside the transaction that commits parcel,
event and order together.
"""

import logging
from dataclasses import dataclass

from django.db import transaction

from orders.events import notify_transition
from orders.models import Order, OrderStatusEvent
from orders.state import (
    TRIGGER_ADMIN_CHANGE_FORM,
    fulfilment_for_status,
    precondition_failures,
    transition_allowed,
)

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
    # task: PR212-delta1 -- adapters are tried in configured order: the
    # first success books the order exactly once and stops the walk; a
    # failure (or missing provider row) falls through to the next adapter.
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
            continue
        return
