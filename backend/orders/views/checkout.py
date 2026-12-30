"""Checkout HTTP endpoints. The logic lives in ``orders.checkout``."""

import logging
from functools import wraps

from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_scope
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.services import resolve_cart
from config.openapi import ERROR_ENVELOPE_REF
from orders import api_docs

from .._deadlock import map_deadlock_exhaustion
from ..access import (
    GUEST_TOKEN_HEADER,
    GUEST_TOKEN_MAX_LENGTH,
    guest_token,
    is_lookup_safe,
    order_not_found,
    resolve_owned_order,
)
from ..checkout.coupons import coupon_merchandise_discount, validate_redeemable_coupon
from ..checkout.inputs import (
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_KEY_MAX_LENGTH,
    IDEMPOTENCY_KEY_PATTERN,
    object_body,
)
from ..checkout.placement import place_order
from ..inventory import with_deadlock_retries
from ..maintenance import maintenance_active
from ..models import Order
from ..serializers import CouponPreviewSerializer, OrderSerializer
from ..state import PAYMENT_METHOD_COD, PAYMENT_METHOD_PREPAID

logger = logging.getLogger(__name__)


def _maintenance_refusal():
    """The one input-independent 503, so it reveals nothing about any order."""
    if not maintenance_active():
        return None
    return Response(
        {"error": "The store is temporarily unavailable for maintenance."},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _maintenance_gated(view):
    """Refuse writes before the view reads a body or calls the gateway."""

    @wraps(view)
    def guarded(request, *args, **kwargs):
        refusal = _maintenance_refusal()
        if refusal is not None:
            return refusal
        return view(request, *args, **kwargs)

    return guarded


def _guest_lookup_miss():
    """One 404 for every miss, so this is no order-existence oracle."""
    return order_not_found()


_CHECKOUT_REQUEST = inline_serializer(
    name="CheckoutRequest",
    fields={
        "full_name": serializers.CharField(),
        "phone": serializers.CharField(),
        "address": serializers.CharField(),
        "city": serializers.CharField(),
        "state": serializers.CharField(),
        "pincode": serializers.CharField(),
        "guest_email": serializers.EmailField(
            required=False,
            help_text="Required for an anonymous guest checkout; ignored "
            "for an authenticated caller.",
        ),
        "coupon_code": serializers.CharField(required=False, allow_blank=True),
        "shipping_method": serializers.CharField(
            required=False,
            allow_blank=True,
            help_text="Delivery option code only, never an amount.",
        ),
        "payment_method": serializers.ChoiceField(
            choices=[PAYMENT_METHOD_PREPAID, PAYMENT_METHOD_COD],
            required=False,
            help_text="Absent means prepaid.",
        ),
        "expected_total": serializers.CharField(
            required=False,
            help_text="The total shown to the shopper, as a decimal string. "
            "A different priced total answers 409 total_changed and places "
            "nothing.",
        ),
    },
)


_APPLY_COUPON_REQUEST = inline_serializer(
    name="ApplyCouponRequest",
    fields={
        "code": serializers.CharField(),
    },
)


@api_docs.checkout
@extend_schema(
    request=_CHECKOUT_REQUEST,
    parameters=[
        OpenApiParameter(
            name=IDEMPOTENCY_KEY_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="Required submission key (max 128 chars); a missing "
            "or blank key is refused 400, and a retry with the same key "
            "collapses onto the order it placed.",
        )
    ],
    responses={
        200: OrderSerializer,
        201: OrderSerializer,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# AllowAny is deliberate: an anonymous caller is a guest, not a 401.
@permission_classes([AllowAny])
@throttle_scope("checkout_guest")
@_maintenance_gated
@map_deadlock_exhaustion
def create_order(request):

    # The key is required at this HTTP entry (#122 C3), so no keyless request can
    # create a payable order.
    raw_key = request.headers.get(IDEMPOTENCY_KEY_HEADER) or ""

    if not raw_key.strip():
        return Response(
            {"error": "Idempotency-Key header is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if len(raw_key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        return Response(
            {"error": "Idempotency-Key is too long"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Matched exactly as received: strip() would hide non-ASCII edge whitespace.
    if not IDEMPOTENCY_KEY_PATTERN.fullmatch(raw_key):
        return Response(
            {
                "error": (
                    "Idempotency-Key may contain only letters, digits, "
                    "'.', '_', ':' and '-'"
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    idempotency_key = raw_key

    # Retry wraps the whole placement (#115): a capture may empty the cart while a
    # deadlocked attempt rolls back, so each attempt re-resolves it.
    return with_deadlock_retries(place_order, request, idempotency_key, attempts=3)


@api_docs.guest_order
@extend_schema(
    auth=[],
    parameters=[
        OpenApiParameter(
            name=GUEST_TOKEN_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="The guest token minted at checkout; it is the "
            "credential, not the order number.",
        )
    ],
    responses={200: OrderSerializer, 404: ERROR_ENVELOPE_REF},
)
@api_view(["GET"])
# AllowAny is deliberate: guests use this endpoint.
@permission_classes([AllowAny])
def guest_order_detail(request, order_number=None):
    token = guest_token(request)
    if not token or len(token) > GUEST_TOKEN_MAX_LENGTH:
        return _guest_lookup_miss()
    # PostgreSQL refuses NUL: treat it as a miss, not a DataError 500 (#82).
    if order_number is not None and not is_lookup_safe(order_number):
        return _guest_lookup_miss()
    lookup = Order.objects.filter(guest_token=token)
    if order_number is not None:
        lookup = lookup.filter(order_number=order_number)
    order = lookup.first()
    if order is None:
        return _guest_lookup_miss()
    try:
        resolved = resolve_owned_order(request, order.pk)
    except Order.DoesNotExist:
        return _guest_lookup_miss()
    return Response(OrderSerializer(resolved).data)


@api_docs.apply_coupon
@extend_schema(
    request=_APPLY_COUPON_REQUEST,
    responses={
        200: CouponPreviewSerializer,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# AllowAny is deliberate: guests use this endpoint.
@permission_classes([AllowAny])
@throttle_scope("coupon")
def apply_coupon(request):

    code = object_body(request.data).get("code")

    if not code:
        return Response(
            {"error": "Coupon code is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Cart first, so a cartless caller cannot probe codes by the error they get.
    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    coupon, subtotal, rejection = validate_redeemable_coupon(code, cart)

    if rejection is not None:
        return rejection

    discount = coupon_merchandise_discount(coupon, subtotal)

    final_total = subtotal - discount

    return Response(
        CouponPreviewSerializer(
            {
                "coupon": coupon.code,
                "subtotal": subtotal,
                "discount": discount,
                "final_total": final_total,
            }
        ).data
    )
