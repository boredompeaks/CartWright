"""Checkout: the order lifecycle's opening move, plus the guest order read and
the public coupon preview. A signed-in customer checks out as themselves; an
anonymous caller becomes a guest order identified by a canonical ``guest_email``
and a one-time bearer token. Order creation owns both collapse guards (duplicate
window and header-keyed idempotency).

The logic lives in ``orders.checkout``; this module holds the HTTP views and
re-exports its public constants and coupon and quote functions."""

import logging
from functools import wraps

from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_scope
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.services import resolve_cart
from config.openapi import ERROR_ENVELOPE_REF

from .._deadlock import map_deadlock_exhaustion
from ..access import GUEST_TOKEN_HEADER as GUEST_TOKEN_HEADER
from ..access import (
    GUEST_TOKEN_MAX_LENGTH,
    guest_token,
    is_lookup_safe,
    order_not_found,
    resolve_owned_order,
)
from ..checkout.coupons import coupon_merchandise_discount, validate_redeemable_coupon
from ..checkout.inputs import (
    EXPECTED_TOTAL_PATTERN,
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_KEY_MAX_LENGTH,
    IDEMPOTENCY_KEY_PATTERN,
    PHONE_PATTERN,
    PINCODE_PATTERN,
    SHIPPING_FIELDS,
    SHIPPING_METHOD_FIELD,
    object_body,
)
from ..checkout.placement import place_order
from ..checkout.pricing import TAX_REFUSED_MESSAGE, quote_cod_total
from ..checkout.replay import (
    GUEST_ORDER_EMAILS_SESSION_KEY,
    GUEST_ORDER_SESSION_KEY,
    GUEST_ORDER_SESSION_LIMIT,
)
from ..checkout.writer import ORDER_NUMBER_ATTEMPTS
from ..inventory import with_deadlock_retries
from ..maintenance import maintenance_active
from ..models import Order
from ..serializers import CouponPreviewSerializer, OrderSerializer
from ..state import PAYMENT_METHOD_COD, PAYMENT_METHOD_PREPAID

__all__ = [
    "EXPECTED_TOTAL_PATTERN",
    "GUEST_ORDER_EMAILS_SESSION_KEY",
    "GUEST_ORDER_SESSION_KEY",
    "GUEST_ORDER_SESSION_LIMIT",
    "GUEST_TOKEN_HEADER",
    "IDEMPOTENCY_KEY_HEADER",
    "IDEMPOTENCY_KEY_MAX_LENGTH",
    "IDEMPOTENCY_KEY_PATTERN",
    "ORDER_NUMBER_ATTEMPTS",
    "PHONE_PATTERN",
    "PINCODE_PATTERN",
    "SHIPPING_FIELDS",
    "SHIPPING_METHOD_FIELD",
    "TAX_REFUSED_MESSAGE",
    "apply_coupon",
    "coupon_merchandise_discount",
    "create_order",
    "guest_order_detail",
    "quote_cod_total",
    "validate_redeemable_coupon",
]

logger = logging.getLogger(__name__)


def _maintenance_active():
    """The view-layer name for the shared availability policy.

    Kept as a local seam so tests can pin the gate without the ops model; the
    policy itself lives in ``orders.maintenance`` for the webhook and the
    future event layer.
    """
    return maintenance_active()


def _maintenance_refusal():
    """The one refusal every write door answers while maintenance is on.

    Constant and input-independent: a caller cannot distinguish an existing
    order from a missing one, or a valid submission from an invalid one,
    through the maintenance response.
    """
    if not _maintenance_active():
        return None
    return Response(
        {"error": "The store is temporarily unavailable for maintenance."},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _maintenance_gated(view):
    """Refuse every write while the store is in maintenance.

    Wraps the view so the gate runs inside DRF's dispatch, before the view
    reads a body, queries an order or calls the gateway. The refusal is
    caller-independent for the callers the view admits: anonymous and
    authenticated submissions get the same 503, so maintenance is one uniform
    store state rather than a per-caller policy. Account-only views keep their
    own auth checks.
    """

    @wraps(view)
    def guarded(request, *args, **kwargs):
        refusal = _maintenance_refusal()
        if refusal is not None:
            return refusal
        return view(request, *args, **kwargs)

    return guarded


# The guest read credential lives in ``orders.access`` beside the ownership
# rule; the header name and width are re-exported from this module because the
# rest of the suite imports them here.


def _guest_checkout_refused():
    """Retained for the ``orders.views`` package re-export.

    The anonymous door now asks for a guest email instead of refusing every
    submission, so nothing on the checkout path calls this.
    """
    return Response(
        {
            "error": (
                "Guest checkout is not available. "
                "Sign in or create an account to place an order."
            )
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _guest_lookup_miss():
    """The one answer every guest lookup failure gets: identical for a bad
    token, an unknown number and somebody else's order, so the endpoint is not
    an order-existence oracle."""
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
# AllowAny is deliberate: an anonymous caller is a guest checkout, not DRF's
# generic 401. An authenticated caller is still scoped to their own orders.
@permission_classes([AllowAny])
@throttle_scope("checkout_guest")
@_maintenance_gated
@map_deadlock_exhaustion
def create_order(request):

    # Same key means the SAME submission; the atomic block dedupes on
    # (owner, key). The key is REQUIRED at this HTTP entry (#122 C3):
    # a missing/blank header is a 400 before any order work, so a keyless
    # request can never create a payable order. The internal dedup
    # helpers below keep their None branches for direct callers.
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

    # The key is stored and later replayed by an equality query, so a value
    # carrying controls (NUL crashes PostgreSQL), whitespace or non-ASCII
    # confusables is refused here -- before any DB write -- rather than at
    # the INSERT/ORM query. See IDEMPOTENCY_KEY_PATTERN. The allowlist runs
    # on the header EXACTLY as received: ``str.strip()`` would hide
    # non-ASCII edge whitespace (e.g. NBSP) that the documented token
    # forbids, so stripping is used only for the blank check above.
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

    # Deadlock retry (#115) wraps the whole placement so each attempt
    # re-resolves and revalidates the cart: a concurrent payment capture
    # may have emptied the cart while a deadlocked attempt rolled back.
    return with_deadlock_retries(place_order, request, idempotency_key, attempts=3)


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
# Opened deliberately: a guest has no session, so the 256-bit token is the
# credential and the lookup below only finds the candidate row.
@permission_classes([AllowAny])
def guest_order_detail(request, order_number=None):
    """GET /api/v1/store/orders/guest/[<order_number>/] — a guest's own order."""
    token = guest_token(request)
    if not token or len(token) > GUEST_TOKEN_MAX_LENGTH:
        return _guest_lookup_miss()
    # A NUL/control byte can never match a stored order number and PostgreSQL
    # refuses NUL in text: treat it as absent so the one 404 stands instead of
    # a DataError 500 (#82).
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


@extend_schema(
    request=_APPLY_COUPON_REQUEST,
    responses={
        200: CouponPreviewSerializer,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: the coupon is validated against the guest's session cart.
@permission_classes([AllowAny])
@throttle_scope("coupon")
def apply_coupon(request):

    code = object_body(request.data).get("code")

    if not code:
        return Response(
            {"error": "Coupon code is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Resolve the cart first, so a cartless caller cannot probe code existence
    # by seeing the coupon error instead of the cart error.
    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    # Every rejection from here shares the one uniform response.
    coupon, subtotal, rejection = validate_redeemable_coupon(code, cart)

    if rejection is not None:
        return rejection

    # Same helper and quantize parity as checkout: the preview shows the exact
    # 2-dp discount the order will store.
    discount = coupon_merchandise_discount(coupon, subtotal)

    final_total = subtotal - discount

    # Decimals stay through the math; the serializer spells 2-dp strings on the
    # wire.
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
