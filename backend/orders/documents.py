"""Creates GST documents when they fall due, not when someone downloads them.

A sweep rather than hooks in the order and shipping code: it sees every writer,
and it cannot fail a payment or a status change.
"""

import logging
from datetime import datetime, time

from django.db.models import F, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from ops.models import InvoiceSettings

from .invoices import INVOICE_TIME_ZONE, InvoiceUnavailable, issue_invoice
from .models import DocumentRefusal, Order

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
    )
    kind = DocumentRefusal.Kind.INVOICE
    # Oldest first, so numbers run in date order.
    batch = _queue(due, kind, "dispatched")
    return sum(_attempt(order, kind, issue_invoice) for order in batch)


def _queue(due, kind, age):
    """A batch of ``due``: refused orders only take the room the others leave,
    least recently tried first, so none of them starves the rest or each other."""
    tried = DocumentRefusal.objects.filter(order=OuterRef("pk"), kind=kind)
    return due.annotate(tried=Subquery(tried.values("attempted_at"))).order_by(
        F("tried").asc(nulls_first=True), age, "pk"
    )[:_BATCH]


def _attempt(order, kind, issue):
    try:
        issue(order)
    except InvoiceUnavailable as exc:
        logger.warning("No GST document for order %s: %s", order.pk, exc.message)
        _refused(order, kind, exc.message)
    except Exception:
        # One order's defect must not stop everyone else's documents.
        logger.exception("GST document failed for order %s", order.pk)
        _refused(order, kind, "unexpected error, see the server log")
    else:
        return 1
    return 0


def _refused(order, kind, reason):
    DocumentRefusal.objects.update_or_create(
        order=order,
        kind=kind,
        defaults={"reason": reason, "attempted_at": timezone.now()},
    )
