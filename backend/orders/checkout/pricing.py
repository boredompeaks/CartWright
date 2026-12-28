"""Delivery, tax and the order total: the one place a total is computed."""

import logging
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from common.money import quantize_money
from shipping.parcel import resolved_lines_weight_grams
from shipping.pricing import (
    ShippingUnavailable,
    adapter_shipping_amount,
    quote_shipping,
)
from tax.policy import InvalidTaxInput, NoMatchingTaxRule, TaxRateUnavailable

from ..models import Coupon
from ..state import PAYMENT_METHOD_COD
from ..tax import (
    TaxUnavailable,
    UnknownRegion,
    quote_order_tax,
    regime_for,
    resolve_policy,
    taxable_lines,
)
from ..tax import enabled as tax_enabled
from .cart_lines import cart_line_rejection, resolve_checkout_cart, scan_cart_lines
from .coupons import resolve_checkout_coupon
from .errors import CodDisabled, CodTotalOverCap
from .inputs import PINCODE_PATTERN, requested_payment_method, requested_shipping_code

# The view's logger name: operators and tests filter on it.
logger = logging.getLogger("orders.views.checkout")


# task: PR215-delta1 -- sentinel: no carrier amount pre-resolved by the caller.
_ADAPTER_NOT_RESOLVED = object()


# Fixed public text: the rate detail is logged, never returned.
TAX_REFUSED_MESSAGE = (
    "Tax could not be priced for this order. Please check the delivery "
    "address and try again."
)


def resolve_adapter_amount(body, cart_items, merchandise_total, line_variants=None):
    """Carrier quote for checkout; callers run this OUTSIDE any tx/lock (PR215-delta1).

    F3: the COD flag is server-derived from the validated payment_method
    (requested_payment_method - the same parser place_order rejects
    invalid values through), never the F2 pre-F3 cod=False hardcode and
    never a raw client flag: an invalid value parses to None here, which
    prices prepaid, while place_order has already refused it with a 400.
    """
    threshold = settings.SHIPPING_FREE_THRESHOLD
    if threshold is not None and merchandise_total >= threshold:
        return None
    return adapter_shipping_amount(
        postal_code=body.get("pincode"),
        weight_grams=resolved_lines_weight_grams(cart_items, line_variants),
        cod=requested_payment_method(body)[0] == PAYMENT_METHOD_COD,
    )


def _price_delivery(
    user,
    body,
    cart_items,
    coupon,
    merchandise_total,
    line_variants=None,
    adapter_amount=_ADAPTER_NOT_RESOLVED,
    lock=True,
):
    """Price the delivery inside the caller's atomic block.

    Returns ``(shipping_quote, shipping_amount, shipping_method_id,
    shipping_method_code, total_amount)``.

    [R-1.07] SPEC-1-B05: price the delivery, HERE - after both collapse
    guards and inside the same atomic block as the order row, so a
    rolled-back checkout takes the shipping cost with it and a collapse can
    never reprice an order that already exists.

    The inputs are the destination the customer typed and the delivery
    OPTION they picked (a method code). Nothing the client sent is read as
    an amount - `shipping_amount`, `shipping_cost`, `shipping` and
    `total_amount` have no reader anywhere in this path, so a forged
    `shipping_amount: 0` cannot reach the total. `lock=True` row-locks the
    matched rate, so a staff edit committing mid-checkout cannot tear the
    amount the order is charged.
    """
    # F2 hybrid: adapter_amount (PR215-delta1: resolved pre-lock by the
    # caller) replaces the static amount below; None keeps the static rate.
    # F3: that pre-lock resolution derives its COD flag server-side from
    # the validated payment_method (see resolve_adapter_amount).
    # PR215-delta1: checkout passes a pre-lock resolved amount; the sentinel
    # path serves direct callers only and must not run under a lock/tx.
    if adapter_amount is _ADAPTER_NOT_RESOLVED:
        adapter_amount = resolve_adapter_amount(
            body, cart_items, merchandise_total, line_variants
        )
    shipping_quote = quote_shipping(
        region=body.get("state"),
        postal_code=body.get("pincode"),
        merchandise_total=merchandise_total,
        method_code=requested_shipping_code(body),
        lock=lock,
    )

    # A quote of None means the store has configured no shipping at
    # all - a real zero charge recorded as one, never a rate of zero
    # standing in for "we could not price this".
    shipping_amount = (
        shipping_quote.amount if shipping_quote is not None else Decimal("0.00")
    )
    if (
        adapter_amount is not None
        and shipping_quote is not None
        and not shipping_quote.free_shipping
    ):
        shipping_amount = adapter_amount
    # A free delivery charge comes from either waiver, and both land
    # on the ONE order-level amount: a merchant-set product flag
    # (SPEC-C-04) or a free-shipping coupon. Convergence here is what
    # keeps the pair from double-counting: there is a single charge
    # to zero, so applying both is byte-identical to applying one.
    #
    # ANY qualifying merchandise line is enough (the spec's first
    # option): the cart has one delivery cost, and a line advertised
    # as shipping free is the reason to waive it. Flip the predicate
    # to ``all(...)`` to require every line to qualify; nothing else
    # in this block changes.
    #
    # The quote above still ran, so an unserviceable destination is
    # still refused -- these waivers waive the charge, not the
    # service -- and only the AMOUNT is zeroed. The quoted method is
    # retained exactly as before, which is what tells this zero apart
    # from the no-shipping-configured zero where the method is null.
    free_delivery = any(item.product.free_shipping for item in cart_items) or (
        coupon is not None and coupon.discount_type == Coupon.FREE_SHIPPING
    )
    if free_delivery:
        shipping_amount = Decimal("0.00")
    shipping_method_id = (
        shipping_quote.method_id if shipping_quote is not None else None
    )
    # [R-8.13] The delivery-option label is snapshotted beside the FK
    # (spec 8.3: an order retains what was actually purchased), so the
    # order still names the option it was charged for after the method
    # row is deleted. Empty exactly when the FK is null for the other
    # reason - the store had no shipping configured - which is what
    # keeps those two cases tellable apart.
    shipping_method_code = (
        shipping_quote.method_code if shipping_quote is not None else ""
    )
    if shipping_quote is None and lock:
        # The silent zero, made audible (SPEC-1-B05): this order is
        # being accepted with no delivery charge because the store has
        # no active shipping method, and nothing else in the request
        # or the response says so. WARNING rather than INFO because
        # the cost is silent revenue, and one line per order placed is
        # a rate an operator can act on - a merchant who sees it can
        # run `manage.py seed_shipping_methods`. The 201 is unchanged:
        # refusing the order is a different decision than this task
        # makes, and a store that has not configured shipping yet is
        # not broken. `shipping_amount` stays the honest 0.00.
        logger.warning(
            "Checkout priced with NO shipping charge for user=%s: the store "
            "has no active shipping method configured (seed one with "
            "`manage.py seed_shipping_methods` to start charging)",
            # task: T-20261118-009: pk, not username; a guest has no user row.
            user.pk if user is not None else "guest",
        )
    total_amount = quantize_money(merchandise_total + shipping_amount)

    return (
        shipping_quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    )


def resolve_tax(body, cart_items, unit_prices, line_variants):
    """``(policy, lines, error)`` for the submission; all None with tax off."""
    # Resolved pre-lock; the pure quote runs inside the transaction. A failure
    # is raised there too, so a keyed replay is answered first.
    tax_policy = None
    tax_lines = None
    tax_error = None
    if tax_enabled():
        try:
            regime = regime_for()
            tax_lines = taxable_lines(
                cart_items=cart_items,
                unit_prices=unit_prices,
                line_variants=line_variants,
                regime=regime,
            )
            tax_policy = resolve_policy(
                body=body,
                lines=tax_lines,
                currency=settings.DEFAULT_CURRENCY,
                as_of=timezone.localdate(),
                regime=regime,
            )
            if tax_policy.regime and tax_policy.regime != regime.code:
                tax_lines = taxable_lines(
                    cart_items=cart_items,
                    unit_prices=unit_prices,
                    line_variants=line_variants,
                    regime=regime_for(tax_policy.regime),
                )
        except (TaxRateUnavailable, TaxUnavailable, InvalidTaxInput) as exc:
            tax_error = exc

    return tax_policy, tax_lines, tax_error


def price_order(
    user,
    body,
    cart_items,
    coupon,
    discount_amount,
    merchandise_total,
    line_variants,
    adapter_amount,
    payment_method,
    tax_policy,
    tax_lines,
    tax_error,
    lock=True,
):
    """``(delivery, tax_quote)``, the one place an order total is computed.

    ``delivery`` is ``_price_delivery``'s tuple with tax in the total. Raises
    every pricing refusal, the COD switch and cap included.
    """
    # Replays answer before pricing, so placed COD orders are still returned.
    if payment_method == PAYMENT_METHOD_COD and not settings.COD_ENABLED:
        raise CodDisabled

    shipping = _price_delivery(
        user,
        body,
        cart_items,
        coupon,
        merchandise_total,
        line_variants,
        adapter_amount=adapter_amount,
        lock=lock,
    )

    # Before any order row exists, so a refusal rolls back whole.
    tax_quote = None
    if tax_error is not None:
        raise tax_error
    if tax_policy is not None:
        tax_quote = quote_order_tax(
            policy=tax_policy,
            lines=tax_lines,
            discount_amount=discount_amount,
            shipping_amount=shipping[1],
        )
        shipping = shipping[:4] + (quantize_money(shipping[4] + tax_quote.tax_payable),)

    # F3 cap: judged on the priced total (shipping[4]) inside the block, so a
    # refusal rolls back whole like a shipping refusal. At the cap is allowed;
    # above it is a 400, never a partial row.
    if payment_method == PAYMENT_METHOD_COD:
        cap = quantize_money(settings.COD_MAX_ORDER_TOTAL)
        if shipping[4] > cap:
            raise CodTotalOverCap

    return shipping, tax_quote


def quote_cod_total(request, body):
    """What a COD checkout of the caller's cart would charge now, or None when it
    would be refused. Read only; checkout stays the authority."""
    if not PINCODE_PATTERN.fullmatch(body["pincode"]):
        return None
    cart, cart_items, rejection = resolve_checkout_cart(request)
    if rejection is not None:
        return None
    (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    ) = scan_cart_lines(cart_items)
    if cart_line_rejection(delisted, unavailable, shape_rejection) is not None:
        return None
    coupon, discount_amount, rejection = resolve_checkout_coupon(
        body, cart, subtotal_amount
    )
    if rejection is not None:
        return None

    body = {**body, "payment_method": PAYMENT_METHOD_COD}
    merchandise_total = subtotal_amount - discount_amount
    tax_policy, tax_lines, tax_error = resolve_tax(
        body, cart_items, unit_prices, line_variants
    )
    try:
        shipping, _tax_quote = price_order(
            request.user if request.user.is_authenticated else None,
            body,
            cart_items,
            coupon,
            discount_amount,
            merchandise_total,
            line_variants,
            resolve_adapter_amount(body, cart_items, merchandise_total, line_variants),
            PAYMENT_METHOD_COD,
            tax_policy,
            tax_lines,
            tax_error,
            lock=False,
        )
    except (
        CodDisabled,
        CodTotalOverCap,
        ShippingUnavailable,
        UnknownRegion,
        NoMatchingTaxRule,
        InvalidTaxInput,
        TaxRateUnavailable,
        TaxUnavailable,
    ):
        return None
    return shipping[4]
