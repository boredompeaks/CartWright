"""The one ORM read of the tax seam: load effective policy rows.

Checkout calls :func:`load_policy` BEFORE it takes its locks; the pure engine
then prices the order from the returned value with no I/O. Rows are
owner-maintained data (``TaxPolicy`` + ``TaxRate``) - there is no external tax
service and no network call in this path.

A policy and its rates are read in ONE SQL statement (a ``TaxRate`` queryset
with ``select_related("policy")``): under PostgreSQL's read-committed default a
parent query plus a separate prefetch query could observe the policy before an
admin save and its rates after it, freezing a charge that matches neither
version (Devin on #353).
"""

from dataclasses import dataclass
from datetime import date

from django.db.models import Q
from django.utils import timezone

from .models import TaxRate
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


def _loaded_rule(rate):
    return LoadedRule(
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


def _loaded(policy, rates):
    return LoadedPolicy(
        code=policy.code,
        version=str(policy.version),
        regime=policy.regime,
        place_of_supply=policy.place_of_supply,
        currency=policy.currency,
        inclusive=policy.inclusive,
        rounding_scope=policy.rounding_scope,
        rounding_mode=policy.rounding_mode,
        discount_basis=policy.discount_basis,
        shipping_taxability=policy.shipping_taxability,
        price_display=policy.price_display,
        reverse_charge_enabled=policy.reverse_charge_enabled,
        effective_from=policy.effective_from,
        effective_to=policy.effective_to,
        rules=tuple(_loaded_rule(rate) for rate in rates),
    )


def effective_policy_rows(*, currency, as_of=None, regime=None):
    """The policy rows effective for ``currency`` at ``as_of`` (one query).

    A policy with no rate rows is absent: it could never be quoted anyway
    (the pure value refuses a policy with no rules).
    """
    as_of = as_of or timezone.localdate()
    rates = (
        TaxRate.objects.filter(
            policy__currency=currency,
            policy__effective_from__lte=as_of,
        )
        .filter(
            Q(policy__effective_to__isnull=True) | Q(policy__effective_to__gte=as_of)
        )
        .select_related("policy")
        .order_by("policy_id", "id")
    )
    if regime:
        rates = rates.filter(policy__regime=regime)
    grouped: dict[int, tuple] = {}
    for rate in rates:
        policy, rules = grouped.setdefault(rate.policy_id, (rate.policy, []))
        rules.append(rate)
    return [_loaded(policy, rules) for policy, rules in grouped.values()]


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
