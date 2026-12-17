"""The one ORM read of the tax seam: load effective policy rows.

Checkout calls :func:`load_policy` BEFORE it takes its locks; the pure engine
then prices the order from the returned value with no I/O. Rows are
owner-maintained data (``TaxPolicy`` + ``TaxRate``) - there is no external tax
service and no network call in this path.

Policy and rates are read in ONE SQL statement (a ``values()`` query over the
reverse FK, a LEFT OUTER JOIN): under PostgreSQL's read-committed default a
parent query plus a separate prefetch query could observe the policy before an
admin save and its rates after it, freezing a charge that matches neither
version (Devin on #353).

A policy with NO rate rows is returned as a candidate with no rules, so the
most specific policy still WINS the selection and then refuses in
:func:`tax.policy.build_policy` - an unresolvable rate never silently falls
back to a broader, older policy (Devin on #353).
"""

from dataclasses import dataclass
from datetime import date

from django.db.models import Q
from django.utils import timezone

from .models import TaxPolicy as TaxPolicyRow
from .policy import select_policy

# Columns of the single joined read. The rate half is prefixed ``rates__`` by
# Django's values() over the reverse FK; a rate-less policy comes back with
# every rate column NULL.
POLICY_VALUE_FIELDS = (
    "id",
    "code",
    "version",
    "regime",
    "place_of_supply",
    "currency",
    "inclusive",
    "rounding_scope",
    "rounding_mode",
    "discount_basis",
    "shipping_taxability",
    "price_display",
    "reverse_charge_enabled",
    "effective_from",
    "effective_to",
)
RULE_VALUE_FIELDS = (
    "id",
    "tax_kind",
    "rate",
    "jurisdiction",
    "inclusive",
    "applies_to",
    "tax_code",
    "hsn_code",
    "reverse_charge",
    "exempt",
    "exemption_reason",
)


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
        tax_kind=rate["rates__tax_kind"],
        rate=rate["rates__rate"],
        jurisdiction=rate["rates__jurisdiction"],
        inclusive=rate["rates__inclusive"],
        applies_to=tuple(rate["rates__applies_to"] or ()),
        tax_code=rate["rates__tax_code"],
        hsn_code=rate["rates__hsn_code"],
        reverse_charge=rate["rates__reverse_charge"],
        exempt=rate["rates__exempt"],
        exemption_reason=rate["rates__exemption_reason"],
    )


def _loaded(policy, rates):
    return LoadedPolicy(
        code=policy["code"],
        version=str(policy["version"]),
        regime=policy["regime"],
        place_of_supply=policy["place_of_supply"],
        currency=policy["currency"],
        inclusive=policy["inclusive"],
        rounding_scope=policy["rounding_scope"],
        rounding_mode=policy["rounding_mode"],
        discount_basis=policy["discount_basis"],
        shipping_taxability=policy["shipping_taxability"],
        price_display=policy["price_display"],
        reverse_charge_enabled=policy["reverse_charge_enabled"],
        effective_from=policy["effective_from"],
        effective_to=policy["effective_to"],
        rules=tuple(_loaded_rule(rate) for rate in rates),
    )


def effective_policy_rows(*, currency, as_of=None, regime=None):
    """The policy rows effective for ``currency`` at ``as_of`` (one query).

    Rate-less policies are included with an empty rule tuple on purpose: they
    are real candidates, and a specific one must refuse rather than lose to a
    broader policy that happens to have rates.
    """
    as_of = as_of or timezone.localdate()
    policies = TaxPolicyRow.objects.filter(
        currency=currency,
        effective_from__lte=as_of,
    ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=as_of))
    if regime:
        policies = policies.filter(regime=regime)
    joined = policies.values(
        *POLICY_VALUE_FIELDS,
        *[f"rates__{name}" for name in RULE_VALUE_FIELDS],
    ).order_by("id", "rates__id")
    grouped: dict[int, tuple] = {}
    for row in joined:
        policy, rates = grouped.setdefault(row["id"], (row, []))
        if row["rates__id"] is not None:
            rates.append(row)
    return [_loaded(policy, rates) for policy, rates in grouped.values()]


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
