"""GST invoice download, for whoever owns the order (account or guest token)."""

from django.http import HttpResponse
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_scope
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from config.openapi import ERROR_ENVELOPE_REF

from ..access import order_not_found, resolve_owned_order
from ..invoice_pdf import render_invoice
from ..invoices import InvoiceUnavailable, issue_invoice
from ..models import Order


@extend_schema(
    responses={
        (200, "application/pdf"): OpenApiTypes.BINARY,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_scope("invoice")
def order_invoice(request: Request, order_id: int) -> HttpResponse:
    try:
        order = resolve_owned_order(request, order_id)
    except Order.DoesNotExist:
        return order_not_found()
    try:
        invoice = issue_invoice(order)
    except InvoiceUnavailable as exc:
        return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
    response = HttpResponse(render_invoice(invoice), content_type="application/pdf")
    filename = f"invoice-{invoice.number.replace('/', '-')}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
