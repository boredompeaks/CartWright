"""Money parsing and scaling rules for refunds."""

from decimal import Decimal

from common.money import (
    DEFAULT_CURRENCY_EXPONENT,
    StorageInexactError,
    currency_exponent,
    is_exact_minor_units,
    quantize_for_storage,
    to_minor_units,
)

from .errors import RefundRefused


def minor_units(amount, currency):
    """``Decimal('10.00') -> 1000``, the provider's unit."""
    return to_minor_units(amount, currency)


def parse_amount(value, currency):
    """A caller-supplied amount as storage money for ``currency``.

    Refused unless positive, finite and exact in both the currency's minor
    units and the store's 2-dp columns. 2-dp currencies round HALF_EVEN.

    Exactness matters: KWD ``1.005`` is whole fils but cannot be stored at 2 dp,
    and JPY ``0.60`` is not a whole yen; either would move different money.
    """
    code = str(currency or "").strip().upper()
    try:
        # Stringified first, so a JSON number never becomes binary-float money.
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        raise RefundRefused("amount must be a decimal amount", code="invalid") from None
    # NaN/Infinity parse as Decimals and comparing one raises, so is_finite() must
    # short-circuit first.
    if not parsed.is_finite() or parsed <= Decimal("0"):
        raise RefundRefused("amount must be a positive decimal amount", code="invalid")
    exponent = currency_exponent(currency)
    if exponent is None:
        raise RefundRefused(f"amount currency {code} has no minor unit", code="invalid")
    if exponent != DEFAULT_CURRENCY_EXPONENT and not is_exact_minor_units(
        parsed, currency
    ):
        raise RefundRefused(
            f"Refund of {parsed} {code} is not an exact number of {code} minor units",
            code="invalid",
        )
    try:
        amount = quantize_for_storage(parsed, currency)
    except StorageInexactError:
        raise RefundRefused(
            f"Refund of {parsed} {code} is not exactly representable in the "
            "store's 2-decimal money columns",
            code="invalid",
        ) from None
    # Too large for 2-dp money: refuse, never raise out of the arithmetic.
    except (ArithmeticError, TypeError, ValueError):
        raise RefundRefused("amount must be a decimal amount", code="invalid") from None
    if amount <= Decimal("0.00"):
        raise RefundRefused("amount must be a positive decimal amount", code="invalid")
    return amount


def has_legacy_capture_scale(order):
    """True for a non-2-dp order captured under the old x100 scale.

    A refund computed locally would move the wrong money: reconcile with the
    gateway first.
    """
    exponent = currency_exponent(order.currency)
    if exponent in (None, 2):
        return False
    if order.razorpay_order_minor_units is None:
        return True
    return order.razorpay_order_minor_units != to_minor_units(
        order.total_amount, order.currency
    )
