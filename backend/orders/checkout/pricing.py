"""Delivery, tax and the order total."""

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

logger = logging.getLogger("orders.views.checkout")


_ADAPTER_NOT_RESOLVED = object()


TAX_REFUSED_MESSAGE = (
    "Tax could not be priced for this order. Please check the delivery "
    "address and try again."
)


def resolve_adapter_amount(body, cart_items, merchandise_total, line_variants=None):
    """Carrier quote. Callers run this outside any transaction or lock."""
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
    """Price delivery from destination and method code; no client amount is read."""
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

    shipping_amount = (
        shipping_quote.amount if shipping_quote is not None else Decimal("0.00")
    )
    if (
        adapter_amount is not None
        and shipping_quote is not None
        and not shipping_quote.free_shipping
    ):
        shipping_amount = adapter_amount
    free_delivery = any(item.product.free_shipping for item in cart_items) or (
        coupon is not None and coupon.discount_type == Coupon.FREE_SHIPPING
    )
    if free_delivery:
        shipping_amount = Decimal("0.00")
    shipping_method_id = (
        shipping_quote.method_id if shipping_quote is not None else None
    )
    shipping_method_code = (
        shipping_quote.method_code if shipping_quote is not None else ""
    )
    if shipping_quote is None and lock:
        logger.warning(
            "Checkout priced with NO shipping charge for user=%s: the store "
            "has no active shipping method configured (seed one with "
            "`manage.py seed_shipping_methods` to start charging)",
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
    """``(policy, lines, error)``; the error is raised later so keyed replays answer first."""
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
    """The one place an order total is computed; raises every pricing refusal."""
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

    if payment_method == PAYMENT_METHOD_COD:
        cap = quantize_money(settings.COD_MAX_ORDER_TOTAL)
        if shipping[4] > cap:
            raise CodTotalOverCap

    return shipping, tax_quote


def quote_cod_total(request, body):
    """What a COD checkout would charge now, or None if it would be refused."""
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
