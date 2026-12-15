"""Shared money helpers.

Every money column is a 2-dp ``DecimalField``, so values are quantized before they
are compared or serialized. The store currency is configurable, but only
currencies whose ISO 4217 minor-unit exponent is two can be represented exactly;
``config.settings`` refuses the others at boot.
"""

from decimal import ROUND_HALF_EVEN, Decimal

TWO_PLACES = Decimal("0.01")

# ISO 4217 minor-unit exponents for the currencies that are not the usual two.
# The conversion helpers still honour these for historical rows: a currency
# that is no longer configurable must not be silently scaled by one hundred.
CURRENCY_EXPONENTS = {
    # zero-decimal
    "BIF": 0,
    "CLP": 0,
    "DJF": 0,
    "GNF": 0,
    "ISK": 0,
    "JPY": 0,
    "KMF": 0,
    "KRW": 0,
    "PYG": 0,
    "RWF": 0,
    "UGX": 0,
    "UYI": 0,
    "VND": 0,
    "VUV": 0,
    "XAF": 0,
    "XOF": 0,
    "XPF": 0,
    # three-decimal
    "BHD": 3,
    "IQD": 3,
    "JOD": 3,
    "KWD": 3,
    "LYD": 3,
    "OMR": 3,
    "TND": 3,
    # four-decimal
    "CLF": 4,
    "UYW": 4,
}

# ISO 4217 codes for non-currency units (precious metals, testing codes, fund
# units): they have no minor unit, so no money amount can be expressed in them.
NO_MINOR_UNIT_CURRENCIES = frozenset(
    {
        "XAU",
        "XAG",
        "XPT",
        "XPD",
        "XDR",
        "XTS",
        "XXX",
        "XSU",
        "XUA",
        "XBA",
        "XBB",
        "XBC",
        "XBD",
        "XFO",
        "XFU",
    }
)

DEFAULT_CURRENCY_EXPONENT = 2


class UnsupportedCurrencyError(ValueError):
    """The currency has no minor unit, so an amount cannot be scaled in it."""


def _currency_code(currency):
    return str(currency or "").strip().upper()


def currency_exponent(currency):
    """Return the ISO 4217 minor-unit exponent for ``currency``.

    Unlisted codes use the ISO default of two; a code with no minor unit
    returns ``None``.
    """
    code = _currency_code(currency)
    if code in NO_MINOR_UNIT_CURRENCIES:
        return None
    return CURRENCY_EXPONENTS.get(code, DEFAULT_CURRENCY_EXPONENT)


def is_supported_currency(currency):
    """True when the 2-dp money columns can represent ``currency`` exactly."""
    code = _currency_code(currency)
    return (
        len(code) == 3
        and code.isascii()
        and code.isalpha()
        and currency_exponent(code) == DEFAULT_CURRENCY_EXPONENT
    )


class StorageInexactError(ValueError):
    """An amount is exact in its currency but not representable in (10, 2)."""


def quantize_money(value, currency=None):
    """Quantize ``value`` with HALF_EVEN (the database adapter's rounding).

    With no ``currency`` (or a currency with no minor unit) this keeps the
    historical 2-dp behaviour every existing caller relies on. When a
    currency is known, quantize to that currency's minor-unit exponent, so
    JPY uses whole units and KWD uses thousandths; INR/USD (2-dp) are
    unchanged.
    """
    exponent = (
        DEFAULT_CURRENCY_EXPONENT if currency is None else currency_exponent(currency)
    )
    if exponent is None:
        exponent = DEFAULT_CURRENCY_EXPONENT
    quantum = (
        TWO_PLACES
        if exponent == DEFAULT_CURRENCY_EXPONENT
        else Decimal(1).scaleb(-exponent)
    )
    return value.quantize(quantum, rounding=ROUND_HALF_EVEN)


def is_storage_exact(amount):
    """True when ``amount`` is numerically unchanged by 2-dp quantization."""
    return amount == amount.quantize(TWO_PLACES, rounding=ROUND_HALF_EVEN)


def quantize_for_storage(value, currency=None):
    """Quantize for a (10, 2) money column, refusing inexact values.

    The value is first quantized to its currency's exponent (the one shared
    HALF_EVEN rounding); if that result cannot be represented exactly at
    2 dp (e.g. KWD ``1.005``), raise :class:`StorageInexactError` instead of
    silently storing a different amount. Returns the 2-dp storage form.
    """
    quantized = quantize_money(value, currency)
    if not is_storage_exact(quantized):
        raise StorageInexactError(
            f"{quantized} is not exactly representable in a (10, 2) money column"
        )
    return quantize_money(quantized)


def to_minor_units(amount, currency):
    """Convert major-unit ``amount`` to integer minor units for ``currency``.

    The amount is quantized with the shared HALF_EVEN rule before scaling, so
    the provider is never asked to round. A zero-decimal currency therefore
    sends ``Decimal('1000.00')`` as 1000, and a three-decimal currency sends
    ``Decimal('1.000')`` as 1000.
    """
    exponent = currency_exponent(currency)
    if exponent is None:
        raise UnsupportedCurrencyError(f"{_currency_code(currency)} has no minor unit")
    quantum = Decimal(1).scaleb(-exponent)
    quantized = amount.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return int(quantized.scaleb(exponent))


def from_minor_units(amount_minor_units, currency):
    """Convert integer minor units for ``currency`` to 2-dp Decimal money.

    The provider amount is exact in the currency's own minor unit, but the
    money columns are 2-dp: a value 2-dp quantization would change (KWD 1015
    -> 1.015) raises :class:`StorageInexactError` rather than being stored as
    a different amount. Storage-exact amounts are quantized with the shared
    HALF_EVEN rule (KWD 1020 -> 1.02, JPY 1000 -> 1000.00).
    """
    exponent = currency_exponent(currency)
    if exponent is None:
        raise UnsupportedCurrencyError(f"{_currency_code(currency)} has no minor unit")
    value = Decimal(amount_minor_units).scaleb(-exponent)
    return quantize_for_storage(value, currency)


def is_exact_minor_units(amount, currency):
    """True when ``amount`` is exactly a whole number of minor units.

    A 2-dp money value can be fractional in a zero-decimal currency (0.60
    JPY). Scaling it would round, so a caller that must move the exact amount
    refuses it first.
    """
    exponent = currency_exponent(currency)
    if exponent is None:
        return False
    scaled = amount.scaleb(exponent)
    return scaled == scaled.to_integral_value()
