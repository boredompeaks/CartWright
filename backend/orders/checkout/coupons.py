"""The coupon rules: redeemability, discount math and the usage hold."""

from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from common.money import quantize_money

from ..inventory import coupon_committed_uses, valid_coupon_hold_count
from ..models import Coupon, Order
from ..serializers import money_string
from .cart_lines import public_unit_price
from .errors import CouponUsageUnavailable
from .inputs import is_coupon_code


def checkout_coupon_code(body, cart):
    """The code this submission names, else the one persisted on the cart.

    [R-9.3.5/R-9.3.6] The coupon applied to the cart persists as cart
    state: when the checkout payload posts no explicit code, the
    persisted one becomes the coupon source. The pre-existing validation
    below still re-runs every rule at checkout time (state may have
    changed since apply), so an invalidated coupon is rejected here
    rather than silently riding the FK into the order; a deleted coupon
    is already gone (SET_NULL) and simply applies nothing.
    """
    coupon_code = body.get("coupon_code")

    if not coupon_code and cart.coupon_id:
        coupon_code = cart.coupon.code

    return coupon_code


def _load_checkout_coupon(coupon_code, subtotal_amount):
    """Resolve and validate a named coupon: coupon, discount, or a 400.

    Returns ``(coupon, discount_amount, rejection)``. A coupon that fails a
    rule stops the checkout here, before the atomic creation block; the
    caller answers with ``rejection`` unchanged.
    """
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
                {"error": "This coupon has reached its usage limit"},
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
                    # The envelope moves this key into details and re-serializes
                    # with DRF's encoder, which would turn a bare Decimal into
                    # the float 5000.0; the wire contract for money is the same
                    # 2-dp string here as everywhere else in the payload.
                    "minimum_order_amount": money_string(coupon.minimum_order_amount),
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    # The coupon-type math lives in one helper so this order row and the
    # public preview can never disagree about what a coupon is worth
    # (F-11). A free-shipping coupon returns 0.00 merchandise discount
    # here; its waiver is applied to the delivery quote below instead.
    discount_amount = coupon_merchandise_discount(coupon, subtotal_amount)

    return coupon, discount_amount, None


def resolve_checkout_coupon(body, cart, subtotal_amount):
    """The coupon and merchandise discount for this submission, or a 400."""
    coupon_code = checkout_coupon_code(body, cart)

    if not coupon_code:
        return None, Decimal("0.00"), None

    return _load_checkout_coupon(coupon_code, subtotal_amount)


def reserve_coupon(coupon, order):
    """Hold one usage slot for ``order`` before it can reach capture.

    # task: T-20261118-002
    ``_load_checkout_coupon`` reads ``used_count`` without a lock, so two
    submissions can both see the last slot free. The Coupon row is the
    serialization point: lock it after the order row this transaction just
    inserted (the writers' Order -> Coupon order) and count the orders that
    still hold the coupon. Those rows ARE the reservations, so a rollback
    releases the slot without restoring a counter, and ``used_count`` stays
    the capture-time record of redemptions that the audit path reads.

    A prepaid hold is bounded by the stock-reservation window and counts
    only orders that can still capture: a captured order is already in
    ``used_count``, and an abandoned pending one stops holding once its
    window lapses. A COD ``cod_pending`` hold is durable instead (wt38,
    #236): it holds until collection, cancellation, or refusal, because
    its cash lands after the window lapses.
    """
    if coupon is None:
        return

    Order.objects.select_for_update().get(pk=order.pk)
    locked_coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)

    if locked_coupon.usage_limit is None:
        return

    # A prepaid hold has the same bounded life as the stock reservation
    # minted beside it: an abandoned pending order stops consuming a slot
    # once the window lapses, with no admin action. A COD hold instead
    # rides the order lifecycle (``valid_coupon_hold_count``): it releases
    # only on cancellation (a cancelled COD row retains ``cod_pending``,
    # so the cancelled exclusion is load-bearing) or RTO refusal, and is
    # committed at collection. Captured/collected orders are not holds --
    # used_count is their record. The capture-time gate in
    # commit_order_sale gives live holds priority over a lapsed prepaid
    # one, so an aged prepaid order that later pays cannot take a slot a
    # later checkout was admitted for.
    held_by_other_orders = valid_coupon_hold_count(locked_coupon, exclude_order=order)
    if (
        coupon_committed_uses(locked_coupon) + held_by_other_orders
        >= locked_coupon.usage_limit
    ):
        raise CouponUsageUnavailable


def _uniform_coupon_rejection():
    """Every coupon failure on the public preview gets this same body and
    status, so the response never reveals whether a code exists."""
    return Response(
        {"error": "Invalid coupon code"}, status=status.HTTP_400_BAD_REQUEST
    )


def validate_redeemable_coupon(code, cart):
    """Shared redeemable gate for the coupon surfaces that resolve against a
    session cart: the full rule set, one uniform body so validation state never
    leaks. Returns ``(coupon, subtotal, None)`` or ``(None, None, rejection)``."""
    if not is_coupon_code(code):
        return None, None, _uniform_coupon_rejection()

    try:
        coupon = Coupon.objects.get(code__iexact=code)

    except Coupon.DoesNotExist:
        return None, None, _uniform_coupon_rejection()

    now = timezone.now()

    # wt38-delta1 (#236): committed uses alone understated a coupon whose
    # last slot is held -- notably by an aged COD hold that outlives the
    # TTL. Cart/preview refuse on effective uses + live holds (uniform
    # body); the locked checkout admission stays authoritative.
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
        # task: T-20261206-002 — preview and checkout share the public
        # variant-derived price, so a minimum-order or discount decision
        # cannot be made against the stale product column. A named
        # variant line previews at that variant's price, like checkout.
        price = public_unit_price(item.product, item.variant)
        if price is None:
            continue
        subtotal += price * item.quantity

    if subtotal < coupon.minimum_order_amount:
        return None, None, _uniform_coupon_rejection()

    return coupon, subtotal, None


def coupon_merchandise_discount(coupon, subtotal):
    """The merchandise discount ``coupon`` grants on ``subtotal``, the one place
    the coupon-type math lives. A free-shipping coupon always returns 0.00: its
    waiver applies to the delivery quote instead."""
    if coupon.discount_type == Coupon.FREE_SHIPPING:
        return Decimal("0.00")

    if coupon.discount_type == "percentage":
        discount = quantize_money((subtotal * coupon.discount_value) / Decimal("100"))

        if coupon.maximum_discount is not None:
            discount = min(discount, coupon.maximum_discount)

    else:
        discount = coupon.discount_value

    return min(discount, subtotal)
