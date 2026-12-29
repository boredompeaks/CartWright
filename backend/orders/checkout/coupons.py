"""Coupon rules: redeemability, discount math and the usage hold."""

from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from common.money import quantize_money

from ..inventory import coupon_committed_uses, valid_coupon_hold_count
from ..models import Coupon, Order
from ..serializers import money_string
from .cart_lines import public_unit_price
from .errors import COUPON_LIMIT_MESSAGE, CouponUsageUnavailable
from .inputs import is_coupon_code


def checkout_coupon_code(body, cart):
    """The submitted code, else the cart's saved one [R-9.3.5]. Every rule re-runs at
    checkout; a deleted coupon is already gone (SET_NULL)."""
    coupon_code = body.get("coupon_code")

    if not coupon_code and cart.coupon_id:
        coupon_code = cart.coupon.code

    return coupon_code


def _load_checkout_coupon(coupon_code, subtotal_amount):
    try:
        coupon = Coupon.objects.get(code__iexact=coupon_code)

    except Coupon.DoesNotExist:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "Invalid coupon code"}, status=status.HTTP_400_BAD_REQUEST
            ),
        )

    if not coupon.active:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon is inactive"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    now = timezone.now()

    if now < coupon.valid_from:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon is not active yet"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if now > coupon.valid_until:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon has expired"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if coupon.usage_limit is not None and coupon.used_count >= coupon.usage_limit:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": COUPON_LIMIT_MESSAGE},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if subtotal_amount < coupon.minimum_order_amount:
        return (
            None,
            Decimal("0.00"),
            Response(
                {
                    "error": "Minimum order amount is required",
                    # A string: DRF's encoder would turn a bare Decimal into the float 5000.0.
                    "minimum_order_amount": money_string(coupon.minimum_order_amount),
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    # Shared with the preview so they cannot disagree (F-11). Free shipping returns
    # 0.00 here and is waived on the delivery quote.
    discount_amount = coupon_merchandise_discount(coupon, subtotal_amount)

    return coupon, discount_amount, None


def resolve_checkout_coupon(body, cart, subtotal_amount):
    coupon_code = checkout_coupon_code(body, cart)

    if not coupon_code:
        return None, Decimal("0.00"), None

    return _load_checkout_coupon(coupon_code, subtotal_amount)


def reserve_coupon(coupon, order):
    """Hold one usage slot before the order can reach capture.

    The earlier ``used_count`` read is unlocked, so two submissions can both see the
    last slot. Lock the coupon after the order row (writers' Order -> Coupon order)
    and count holding orders: those rows are the reservation, so a rollback frees
    the slot. ``used_count`` stays the capture-time record.

    A prepaid hold lapses with the stock-reservation window. A COD ``cod_pending``
    hold lasts until collection, cancellation or refusal (#236); cancelled COD rows
    keep ``cod_pending``, so the cancelled exclusion is load-bearing."""
    if coupon is None:
        return

    Order.objects.select_for_update().get(pk=order.pk)
    locked_coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)

    if locked_coupon.usage_limit is None:
        return

    held_by_other_orders = valid_coupon_hold_count(locked_coupon, exclude_order=order)
    if (
        coupon_committed_uses(locked_coupon) + held_by_other_orders
        >= locked_coupon.usage_limit
    ):
        raise CouponUsageUnavailable


def _uniform_coupon_rejection():
    return Response(
        {"error": "Invalid coupon code"}, status=status.HTTP_400_BAD_REQUEST
    )


def validate_redeemable_coupon(code, cart):
    """``(coupon, subtotal, None)`` or ``(None, None, rejection)``. Every failure answers
    alike, so codes cannot be probed."""
    if not is_coupon_code(code):
        return None, None, _uniform_coupon_rejection()

    try:
        coupon = Coupon.objects.get(code__iexact=code)

    except Coupon.DoesNotExist:
        return None, None, _uniform_coupon_rejection()

    now = timezone.now()

    # Committed uses plus live holds (#236): an aged COD hold can take the last slot.
    # The locked checkout admission stays authoritative.
    if (
        not coupon.active
        or now < coupon.valid_from
        or now > coupon.valid_until
        or (
            coupon.usage_limit is not None
            and coupon_committed_uses(coupon) + valid_coupon_hold_count(coupon)
            >= coupon.usage_limit
        )
    ):
        return None, None, _uniform_coupon_rejection()

    subtotal = Decimal("0.00")

    for item in cart.items.select_related("product", "variant"):
        price = public_unit_price(item.product, item.variant)
        if price is None:
            continue
        subtotal += price * item.quantity

    if subtotal < coupon.minimum_order_amount:
        return None, None, _uniform_coupon_rejection()

    return coupon, subtotal, None


def coupon_merchandise_discount(coupon, subtotal):
    """The only discount math. A free-shipping coupon discounts no merchandise: it is
    waived on the delivery quote."""
    if coupon.discount_type == Coupon.FREE_SHIPPING:
        return Decimal("0.00")

    if coupon.discount_type == "percentage":
        discount = quantize_money((subtotal * coupon.discount_value) / Decimal("100"))

        if coupon.maximum_discount is not None:
            discount = min(discount, coupon.maximum_discount)

    else:
        discount = coupon.discount_value

    return min(discount, subtotal)
