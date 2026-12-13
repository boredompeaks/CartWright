"""Celery task: polling fallback for carrier tracking (F2).

Webhook-primary, poll-fallback: each tick syncs every non-terminal
shipment that carries an AWB under an enabled adapter. Terminal means
delivered only -- the one state F1's sync refuses to move past; an
exception parcel can still recover in transit, so it keeps polling.
Beat registers this task only while Shiprocket is enabled (settings).
"""

import logging

from celery import shared_task

from .lifecycle import sync_shipment_tracking
from .models import Shipment
from .provider import get_adapter_for_code, get_shipping_adapters

logger = logging.getLogger("shipping.tasks")


@shared_task(name="shipping.tasks.poll_shipment_tracking")
def poll_shipment_tracking():
    """Sync tracking for every live AWB shipment; returns events appended."""
    appended_total = 0
    enabled_codes = [
        adapter.code for adapter in get_shipping_adapters() if adapter.code
    ]
    if not enabled_codes:
        return 0
    shipments = (
        Shipment.objects.select_related("provider")
        .filter(
            provider__code__in=enabled_codes,
            provider__is_active=True,
        )
        .exclude(tracking_number="")
        .exclude(status=Shipment.Status.DELIVERED)
        .order_by("pk")
    )
    for shipment in shipments:
        adapter = get_adapter_for_code(shipment.provider.code)
        if adapter is None:
            continue
        try:
            appended = sync_shipment_tracking(shipment, adapter)
        except Exception:
            logger.exception(
                "Tracking poll failed for shipment %s; will retry next tick",
                shipment.tracking_number,
            )
            continue
        appended_total += len(appended)
    return appended_total
