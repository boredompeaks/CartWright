"""Django admin for the orders app, one module per admin surface. Import from
``orders.admin``."""

from .coupon import CouponAdmin
from .document_refusal import DocumentRefusalAdmin
from .order import (
    SHORT_ADDRESS_MAX_LENGTH,
    IssueRefundForm,
    OrderAdmin,
    OrderItemInline,
    OrderItemPackingInline,
)
from .refund import RefundAdmin
from .refund_request import RefundRequestAdmin, RefundRequestDecisionNoteForm
from .return_request import (
    RETURN_CAPABILITY_MAP,
    RETURNS_READ,
    RETURNS_WRITE,
    ReturnRequestAdmin,
    ReturnRequestAdminForm,
    ReturnRequestLineInline,
)
from .status_event import OrderStatusEventAdmin
from .tax_line import OrderTaxLineAdmin

__all__ = [
    "CouponAdmin",
    "DocumentRefusalAdmin",
    "IssueRefundForm",
    "OrderAdmin",
    "OrderItemInline",
    "OrderItemPackingInline",
    "OrderStatusEventAdmin",
    "OrderTaxLineAdmin",
    "RETURNS_READ",
    "RETURNS_WRITE",
    "RETURN_CAPABILITY_MAP",
    "RefundAdmin",
    "RefundRequestAdmin",
    "RefundRequestDecisionNoteForm",
    "ReturnRequestAdmin",
    "ReturnRequestAdminForm",
    "ReturnRequestLineInline",
    "SHORT_ADDRESS_MAX_LENGTH",
]
