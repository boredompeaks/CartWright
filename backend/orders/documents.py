"""Creates GST documents when they fall due, not when someone downloads them.

A sweep rather than hooks in the order and shipping code: it sees every writer,
and it cannot fail a payment or a status change.
"""

import logging
from datetime import datetime, time

from django.db.models import CharField, Q, Value
from django.db.models.functions import Cast, Coalesce, Concat

from ops.models import InvoiceSettings

from .credit_notes import issue_credit_notes
from .invoices import INVOICE_TIME_ZONE, InvoiceUnavailable, issue_invoice
from .models import CreditNote, Order, Refund, ReturnRequest
from .state import PAYMENT_METHOD_COD

logger = logging.getLogger("orders.documents")

_BATCH = 500


def issue_due_documents():
    """One pass; returns how many documents it created."""
    settings = InvoiceSettings.load()
    if not (settings.address and settings.gstin and settings.issue_from):
        return 0
    # Invoices first: a credit note needs the invoice it reverses.
    return _invoices(settings.issue_from) + _credit_notes()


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


def _credit_notes():
    """Invoiced orders with a refund or cash-parcel event not yet credited."""
    noted = CreditNote.objects.values("source_key")

    def missing(queryset, prefix, field):
        key = Concat(Value(prefix), Cast(field, CharField()), output_field=CharField())
        return queryset.annotate(key=key).exclude(key__in=noted)

    cash = Order.objects.filter(payment_method=PAYMENT_METHOD_COD)
    refunds = Refund.objects.filter(
        status=Refund.Status.PROCESSED, gateway_refund_id__isnull=False
    )
    returns = ReturnRequest.objects.filter(order__in=cash, received_at__isnull=False)
    closed = cash.filter(Q(payment_status="cod_refused") | Q(status="cancelled"))
    due = Order.objects.filter(invoice__isnull=False).filter(
        Q(pk__in=missing(refunds, "refund:", "gateway_refund_id").values("order_id"))
        | Q(pk__in=missing(returns, "return:", "pk").values("order_id"))
        | Q(pk__in=missing(closed, "closed:", "pk").values("pk"))
    )
    before = CreditNote.objects.count()
    for order in due.order_by("updated_at", "pk")[:_BATCH]:
        _attempt(order, issue_credit_notes)
    return CreditNote.objects.count() - before


def _attempt(order, issue):
    try:
        issue(order)
    except InvoiceUnavailable as exc:
        logger.warning("No GST document for order %s: %s", order.pk, exc.message)
        return 0
    return 1
