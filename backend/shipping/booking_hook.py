"""Sale-committed lifecycle hook that queues carrier bookings.

Split out of ``shipping.lifecycle`` so the hook can import the booking
worker at module level without a lifecycle/tasks cycle.
"""

import logging

from orders.models import Order

from .lifecycle import _provider_row_for_adapter, create_booking_intent
from .provider import get_shipping_adapters
from .tasks import book_shipment_task

# Log records stay on the logger name the hook has always used.
logger = logging.getLogger("shipping.lifecycle")


def book_shipment_on_sale_committed(event):
    """Lifecycle hook: queue a carrier booking for every sale-committed order.

    ``order.sale_committed`` fires on-commit after the money-moving sale
    transaction commits (verify + webhook paths share it). The hook itself
    makes NO carrier call (owner ruling: sync-in-request rejected, same
    class as #193): it persists a cheap booking intent for the first
    adapter in configured order that has an active provider row --
    PR212-delta1's in-order walk, with the network hop moved to the
    ``shipping.tasks.book_shipment_task`` worker, which owns the
    fallthrough/exactly-once walk. A missing provider row logs ERROR and
    falls through, exactly as the sync walk did. With no adapter enabled
    this is a strict no-op, keeping the default behaviour byte-identical.
    DB failures while persisting intent propagate (that is DB, not carrier).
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
        provider = _provider_row_for_adapter(adapter)
        if provider is None:
            logger.error(
                "Shipping adapter %r is enabled but no active "
                "ShippingProvider row matches its code; order %s not booked",
                getattr(adapter, "code", None),
                order.pk,
            )
            continue
        intent, created = create_booking_intent(order, adapter, provider)
        # PR215-delta1: enqueue only the emit that created the intent.
        if created:
            _enqueue_booking(intent)
        return


def _enqueue_booking(shipment):
    """Hand one intent shipment to the booking worker; never raise carrier-side.

    A broker outage leaves the intent row persisted (staff-visible, queued
    marker set) and is logged at ERROR: the sale already committed and the
    order must not be entangled with the queue's health.
    """
    try:
        book_shipment_task.delay(shipment.pk)
    except Exception:
        logger.exception(
            "Booking enqueue failed for shipment %s; intent persists for staff",
            shipment.pk,
        )
