"""Creates GST documents when they fall due, not when someone downloads them.

A sweep rather than hooks in the order and shipping code: it sees every writer,
and it cannot fail a payment or a status change.
"""

import logging
from datetime import datetime, time

from django.db.models.functions import Coalesce

from ops.models import InvoiceSettings

from .invoices import INVOICE_TIME_ZONE, InvoiceUnavailable, issue_invoice
from .models import Order

logger = logging.getLogger("orders.documents")

_BATCH = 500


def issue_due_documents():
    """One pass; returns how many documents it created."""
    settings = InvoiceSettings.load()
    if not (settings.address and settings.gstin and settings.issue_from):
        return 0
    return _invoices(settings.issue_from)


def _invoices(starts):
    since = datetime.combine(starts, time.min, tzinfo=INVOICE_TIME_ZONE)
    due = (
        Order.objects.filter(invoice__isnull=True)
        .annotate(dispatched=Coalesce("shipped_at", "delivered_at"))
        .filter(dispatched__gte=since)
        # Oldest first, so numbers run in date order.
        .order_by("dispatched", "pk")[:_BATCH]
    )
    return sum(_attempt(order, issue_invoice) for order in due)


def _attempt(order, issue):
    try:
        issue(order)
    except InvoiceUnavailable as exc:
        logger.warning("No GST document for order %s: %s", order.pk, exc.message)
        return 0
    return 1
