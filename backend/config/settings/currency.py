"""Store currency and tax policy.

Imported after shipping: that is the order the boot warnings and refusals run in."""

import logging
import os
import re

from django.core.exceptions import ImproperlyConfigured

from common.money import currency_exponent, is_supported_currency

from .env import _env_bool, settings_logger_name

# ISO 4217 currency codes are exactly three uppercase letters.
_ISO_4217 = re.compile(r"^[A-Z]{3}$")


def _env_currency(name, default):
    """Resolve an ISO 4217 currency code.

    A malformed code falls back with a warning. A well-formed code whose
    minor-unit exponent the 2-dp money columns cannot represent is a
    deployment error: booting would silently mis-scale every charge, so the
    import fails with a message naming the currency and its exponent.
    """
    raw = os.getenv(name, "").strip().upper()
    if _ISO_4217.fullmatch(raw):
        if not is_supported_currency(raw):
            exponent = currency_exponent(raw)
            detail = (
                "it has no minor unit"
                if exponent is None
                else f"its minor-unit exponent is {exponent}, not 2"
            )
            raise ImproperlyConfigured(
                f"{name}={raw} is not a supported currency: {detail}. "
                "The store's money columns are 2-dp, so only 2-decimal "
                "ISO 4217 currencies can be configured."
            )
        return raw
    if raw:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


# The store currency orders are minted and charged in. Env-driven, not
# merchant-editable, because changing it would reprice historical rows.
DEFAULT_CURRENCY = _env_currency("DEFAULT_CURRENCY", "INR")

# Off by default. Once on, an unresolvable rate refuses checkout.
TAX_POLICY_ENABLED = _env_bool("TAX_POLICY_ENABLED", False)

# The registered regime used when a policy row does not name one; GST is the
# launch regime, VAT the second shipped one, downstream registers more.
TAX_REGIME = (os.getenv("TAX_REGIME") or "IN-GST").strip().upper()

# Seller's own jurisdiction (e.g. IN-KA) and the destination country used when
# the checkout address has only a state; both feed place-of-supply resolution.
TAX_SELLER_JURISDICTION = (os.getenv("TAX_SELLER_JURISDICTION") or "").strip().upper()

TAX_DEFAULT_COUNTRY = (os.getenv("TAX_DEFAULT_COUNTRY") or "").strip().upper()
