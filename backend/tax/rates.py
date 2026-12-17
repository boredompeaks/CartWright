"""The one ORM read of the tax seam: load effective policy rows.

Checkout calls :func:`load_policy` BEFORE it takes its locks; the pure engine
then prices the order from the returned value with no I/O. Rows are
owner-maintained data (``TaxPolicy`` + ``TaxRate``) - there is no external tax
service and no network call in this path.
"""

from dataclasses import dataclass
from datetime import date

from django.db.models import Q
from django.utils import timezone

from .models import TaxPolicy as TaxPolicyRow
from .policy import select_policy


@dataclass(frozen=True)
class LoadedRule:
    """One rate row as the pure engine reads it (duck-typed, no ORM)."""

    tax_kind: str
    rate: object
    jurisdiction: str
    inclusive: bool
    applies_to: tuple
    tax_code: str
    hsn_code: str
    reverse_charge: bool
    exempt: bool
    exemption_reason: str


@dataclass(frozen=True)
class LoadedPolicy:
    """One policy row + its rules, shaped for :func:`tax.policy.select_policy`."""

    code: str
    version: str
    regime: str
    place_of_supply: str
    currency: str
    inclusive: bool
    rounding_scope: str
    rounding_mode: str
    discount_basis: str
    shipping_taxability: str
    price_display: str
    reverse_charge_enabled: bool
    effective_from: date
    effective_to: date | None
    rules: tuple


def _loaded(row):
    return LoadedPolicy(
        code=row.code,
        version=str(row.version),
        regime=row.regime,
        place_of_supply=row.place_of_supply,
        currency=row.currency,
        inclusive=row.inclusive,
        rounding_scope=row.rounding_scope,
        rounding_mode=row.rounding_mode,
        discount_basis=row.discount_basis,
        shipping_taxability=row.shipping_taxability,
        price_display=row.price_display,
        reverse_charge_enabled=row.reverse_charge_enabled,
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        rules=tuple(
            LoadedRule(
                tax_kind=rate.tax_kind,
                rate=rate.rate,
                jurisdiction=rate.jurisdiction,
                inclusive=rate.inclusive,
                applies_to=tuple(rate.applies_to or ()),
                tax_code=rate.tax_code,
                hsn_code=rate.hsn_code,
                reverse_charge=rate.reverse_charge,
                exempt=rate.exempt,
                exemption_reason=rate.exemption_reason,
            )
            for rate in row.rates.all()
        ),
    )


def effective_policy_rows(*, currency, as_of=None, regime=None):
    """The policy rows effective for ``currency`` at ``as_of`` (a plain read)."""
    as_of = as_of or timezone.localdate()
    rows = TaxPolicyRow.objects.filter(
        currency=currency,
        effective_from__lte=as_of,
    ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=as_of))
    if regime:
        rows = rows.filter(regime=regime)
    return [_loaded(row) for row in rows.prefetch_related("rates")]


def load_policy(*, place_of_supply, currency, as_of=None, regime=None):
    """Resolve the effective :class:`TaxPolicy` value or refuse.

    A refusal (:class:`tax.policy.TaxRateUnavailable`) is the documented
    behaviour: checkout never falls back to zero tax.
    """
    return select_policy(
        place_of_supply=place_of_supply,
        currency=currency,
        as_of=as_of or timezone.localdate(),
        rates=effective_policy_rows(currency=currency, as_of=as_of, regime=regime),
    )
