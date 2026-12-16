"""Live INR conversion for entitlement metering.

GMV is metered in ONE canonical unit: INR minor units (paise). Every order's
net revenue is converted from its own currency with a LIVE rate stored in
``ops.CurrencyRate`` - a table refreshed by ``manage.py refresh_currency_rates``
from a configured rate source (never a hardcoded dict). A missing, stale or
non-positive rate raises :class:`MeteringRateUnavailable`: metering can never
silently report zero GMV as compliant.

Rates are money configuration, never customer data: nothing here adds a field
to the telemetry payload.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.utils import timezone

INR = "INR"
DEFAULT_RATE_MAX_AGE_SECONDS = 24 * 60 * 60


class MeteringRateUnavailable(Exception):
    """No usable live INR rate: metering must fail loudly, never meter 0."""


def _max_age_seconds():
    raw = getattr(
        settings, "CURRENCY_RATE_MAX_AGE_SECONDS", DEFAULT_RATE_MAX_AGE_SECONDS
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RATE_MAX_AGE_SECONDS
    return value if value > 0 else DEFAULT_RATE_MAX_AGE_SECONDS


def rate_to_inr(currency, *, now=None):
    """INR per one major unit of ``currency``; raises when unusable."""
    code = str(currency or INR).strip().upper() or INR
    if code == INR:
        return Decimal(1)
    from ops.models import CurrencyRate

    current = now or timezone.now()
    row = CurrencyRate.objects.filter(currency=code).first()
    if row is None:
        raise MeteringRateUnavailable(f"no INR rate recorded for {code}")
    rate = Decimal(row.rate_to_inr)
    if rate <= 0:
        raise MeteringRateUnavailable(f"non-positive INR rate for {code}: {rate}")
    if row.as_of is None or (current - row.as_of).total_seconds() > _max_age_seconds():
        raise MeteringRateUnavailable(f"stale INR rate for {code}: as_of={row.as_of}")
    return rate


def to_inr_minor(amount_major, currency, *, now=None):
    """Major units of ``currency`` -> integer INR minor units (paise)."""
    amount = (
        amount_major
        if isinstance(amount_major, Decimal)
        else Decimal(str(amount_major))
    )
    if amount <= 0:
        # Zero converts to zero under every rate; no rate row is needed.
        return 0
    inr = amount * rate_to_inr(currency, now=now)
    return int((inr * 100).to_integral_value(rounding=ROUND_HALF_UP))


def minor_to_inr_minor(amount_minor, currency, *, now=None):
    """Minor units of ``currency`` -> integer INR minor units (paise)."""
    value = int(amount_minor)
    if value == 0:
        return 0
    inr = Decimal(value) * rate_to_inr(currency, now=now)
    return int(inr.to_integral_value(rounding=ROUND_HALF_UP))
