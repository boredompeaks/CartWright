"""Django admin for the orders app, one module per admin surface."""

from .coupon import CouponAdmin
from .order import OrderAdmin, OrderItemInline
from .refund import RefundAdmin
from .refund_request import RefundRequestAdmin
from .return_request import (
    RETURNS_READ,
    RETURNS_WRITE,
    ReturnRequestAdmin,
    ReturnRequestAdminForm,
)
from .status_event import OrderStatusEventAdmin
from .tax_line import OrderTaxLineAdmin

__all__ = [
    "RETURNS_READ",
    "RETURNS_WRITE",
    "CouponAdmin",
    "OrderAdmin",
    "OrderItemInline",
    "OrderStatusEventAdmin",
    "OrderTaxLineAdmin",
    "RefundAdmin",
    "RefundRequestAdmin",
    "ReturnRequestAdmin",
    "ReturnRequestAdminForm",
]
