"""Creates GST documents when they fall due, not when someone downloads them.

A sweep rather than hooks in the order and shipping code: it sees every writer,
and it cannot fail a payment or a status change.
"""

import logging
from datetime import datetime, time

from django.db.models import CharField, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Cast, Coalesce, Concat
from django.utils import timezone

from ops.models import InvoiceSettings

from .credit_notes import issue_credit_notes
from .invoices import INVOICE_TIME_ZONE, InvoiceUnavailable, issue_invoice
from .models import CreditNote, DocumentRefusal, Order, Refund, ReturnRequest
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
    )
    kind = DocumentRefusal.Kind.INVOICE
    # Oldest first, so numbers run in date order.
    batch = _queue(due, kind, "dispatched")
    return sum(_attempt(order, kind, issue_invoice) for order in batch)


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
    kind = DocumentRefusal.Kind.CREDIT_NOTE
    before = CreditNote.objects.count()
    for order in _queue(due, kind, "updated_at"):
        _attempt(order, kind, _credit)
    return CreditNote.objects.count() - before


def _credit(order):
    """Raise when a due order yields no note, so that it queues like a refusal."""
    notes = CreditNote.objects.filter(invoice__order=order)
    before = notes.count()
    issue_credit_notes(order)
    if notes.count() == before:
        raise InvoiceUnavailable("nothing is left to credit on this order")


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
