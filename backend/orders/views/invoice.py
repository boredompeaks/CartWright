"""GST document downloads, for whoever owns the order (account or guest token)."""

from django.http import HttpResponse
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_scope
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from config.openapi import ERROR_ENVELOPE_REF
from orders import api_docs

from ..access import order_not_found, resolve_owned_order
from ..credit_notes import issue_credit_notes, issued_credit_notes
from ..invoice_pdf import invoice_response
from ..invoices import InvoiceUnavailable, issue_invoice, issued_invoice
from ..models import Order

_PDF_SCHEMA = extend_schema(
    responses={
        (200, "application/pdf"): OpenApiTypes.BINARY,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)


def _download(request, order_id, respond):
    try:
        order = resolve_owned_order(request, order_id)
    except Order.DoesNotExist:
        return order_not_found()
    try:
        return respond(order)
    except InvoiceUnavailable as exc:
        return Response({"error": exc.public_message}, status=status.HTTP_409_CONFLICT)


def invoice_download(order, *, issue=True, early=False):
    invoice = issue_invoice(order, early=early) if issue else issued_invoice(order)
    return invoice_response(invoice)


def credit_note_download(order, *, issue=True, early=False):
    notes = issue_credit_notes(order) if issue else issued_credit_notes(order)
    return invoice_response(*notes, stem="credit-note")


@api_docs.invoice
@_PDF_SCHEMA
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_scope("invoice")
def order_invoice(request: Request, order_id: int) -> HttpResponse:
    return _download(request, order_id, invoice_download)


@api_docs.credit_note
@_PDF_SCHEMA
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_scope("invoice")
def order_credit_note(request: Request, order_id: int) -> HttpResponse:
    return _download(request, order_id, credit_note_download)
