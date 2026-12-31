"""Server-side shipping pricing, shared by the storefront estimate and checkout.

An unresolvable method or destination is a refusal, never a zero; only "no
shipping configured at all" quotes zero. Inside a method the most specific
rate wins, across methods the cheapest does.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.db.models import Q

from common.money import quantize_money

from .models import ShippingMethod, ShippingProvider, ShippingRate
from .provider import ShippingProviderUnavailable, get_shipping_adapters

logger = logging.getLogger("shipping.pricing")

# Distinct public messages so a refusal names which question was wrong.
UNKNOWN_METHOD_MESSAGE = "The selected shipping method is not available"
UNSERVICEABLE_MESSAGE = (
    "Shipping is not available for this destination. "
    "Please check your delivery address."
)


class ShippingUnavailable(Exception):
    """No active rate can serve this submission.

    Raised, never returned as a zero, and mapped to a 400 by both callers; it
    carries no store data beyond the public messages.
    """

    def __init__(self, public_message: str):
        super().__init__(public_message)
        self.public_message = public_message


@dataclass(frozen=True)
class ShippingQuote:
    """One priced delivery option for one destination.

    ``free_shipping`` says the threshold produced the amount; ``method_id`` is
    the server-side key checkout stores, while ``method_code`` is the client
    identity.
    """

    method_code: str
    method_name: str
    method_id: int
    amount: Decimal
    free_shipping: bool


def shipping_configured() -> bool:
    """Whether the store has switched shipping on at all.

    "No shipping configured" is not "destination unserviceable" — conflating
    them is the silent free shipment this module refuses.
    """
    configured: bool = ShippingMethod.objects.filter(is_active=True).exists()
    return configured


def _geography_conditions(region: str, postal_code: str) -> tuple[Q, Q]:
    """The two SQL conditions a rate's geography rules translate to.

    A wildcard is the empty string on the rate, and enumerating the
    destination's prefixes turns a prefix match into a query the database can
    answer.
    """
    prefixes = {postal_code[:length] for length in range(len(postal_code) + 1)}
    return (
        Q(region__iexact="") | Q(region__iexact=region),
        Q(postal_code_prefix="") | Q(postal_code_prefix__in=prefixes),
    )


def _candidate_rates(
    *,
    region: str,
    postal_code: str,
    method_code: str | None = None,
    lock: bool = False,
) -> list[ShippingRate]:
    """Every active rate that can serve this destination.

    The destination is normalized here so a stray space cannot refuse a valid
    order; ``lock`` gives checkout a committed rate while staff may be editing
    it.
    """
    region = (region or "").strip()
    postal_code = (postal_code or "").strip()
    region_condition, prefix_condition = _geography_conditions(region, postal_code)
    rates = ShippingRate.objects.select_related("method").filter(
        Q(is_active=True, method__is_active=True) & region_condition & prefix_condition
    )
    if method_code is not None:
        rates = rates.filter(method__code=method_code)
    if lock:
        # Only the rate rows this quote reads are locked. The joined method
        # row is read-only here, and FOR UPDATE on the join also locked it:
        # every checkout then serialized on the hot method row and a
        # capture's deferred FK check on that row could invert against a
        # checkout holding it (docs/conventions.md, "Lock order").
        rates = rates.select_for_update(of=("self",))
    # Deterministic input order so the winner never depends on the database's
    # freedom to return rows in any order it likes.
    return list(rates.order_by("pk"))


def _specificity(rate: ShippingRate) -> int:
    """How narrowly a rate pins itself to the destination.

    Specificity beats price only WITHIN one method, so a regional rate is not
    undercut by the national rate it was written to override.
    """
    return int(bool(rate.region)) + int(bool(rate.postal_code_prefix))


def _rate_rank(rate: ShippingRate) -> tuple[int, Decimal, str, int]:
    """The total order over one method's matching rates: narrowest, then
    cheapest, then a stable tiebreak.

    The tiebreak keys exist so two equal rates always resolve the same way — an
    order priced by a coin toss cannot be reconciled.
    """
    return (-_specificity(rate), rate.amount, rate.method.code, rate.pk)


def _method_rank(rate: ShippingRate) -> tuple[Decimal, str, int]:
    """The total order over methods when the customer expressed no preference.

    Cheapest first, deliberately not specificity: ranking by it would hand an
    unsolicited customer the expensive regional option.
    """
    return (rate.amount, rate.method.code, rate.pk)


def _best_rate_per_method(rates: Iterable[ShippingRate]) -> dict[int, ShippingRate]:
    """One rate per method: each method's own ``_rate_rank`` winner."""
    winners: dict[int, ShippingRate] = {}
    for rate in rates:
        current = winners.get(rate.method_id)
        if current is None or _rate_rank(rate) < _rate_rank(current):
            winners[rate.method_id] = rate
    return winners


def _charge(rate_amount: Decimal, merchandise_total: Decimal) -> tuple[Decimal, bool]:
    """``(amount, free_shipping)``: the rate, or zero when the threshold is met.

    The threshold compares against the discounted merchandise total the caller
    already computed, and the result is quantized.
    """
    threshold = settings.SHIPPING_FREE_THRESHOLD
    if threshold is not None and merchandise_total >= threshold:
        return quantize_money(Decimal("0.00")), True
    return quantize_money(rate_amount), False


def _quote(rate: ShippingRate, merchandise_total: Decimal) -> ShippingQuote:
    amount, free_shipping = _charge(rate.amount, merchandise_total)
    return ShippingQuote(
        method_code=rate.method.code,
        method_name=rate.method.name,
        method_id=rate.method_id,
        amount=amount,
        free_shipping=free_shipping,
    )


def _method_resolves(method_code: str) -> bool:
    """Whether the named method exists and is offerable.

    Checked separately so an unknown method and an unserviceable destination
    get their own answers.
    """
    resolved: bool = ShippingMethod.objects.filter(
        code=method_code,
        is_active=True,
    ).exists()
    return resolved


def quote_shipping(
    *,
    region: str,
    postal_code: str,
    merchandise_total: Decimal,
    method_code: str | None = None,
    lock: bool = False,
) -> ShippingQuote | None:
    """The one shipping amount for this destination, or None when the store has
    configured no shipping at all.

    ``method_code`` is the client's delivery option, never an amount; raises
    ``ShippingUnavailable`` for an unresolved method or unserviceable
    destination.
    """
    if method_code is not None and not _method_resolves(method_code):
        raise ShippingUnavailable(UNKNOWN_METHOD_MESSAGE)

    rates = _candidate_rates(
        region=region,
        postal_code=postal_code,
        method_code=method_code,
        lock=lock,
    )
    if not rates:
        if not shipping_configured():
            return None
        raise ShippingUnavailable(UNSERVICEABLE_MESSAGE)

    if method_code is not None:
        # A named method is priced on its own terms: no other method competes.
        return _quote(min(rates, key=_rate_rank), merchandise_total)

    return _quote(
        min(_best_rate_per_method(rates).values(), key=_method_rank),
        merchandise_total,
    )


def adapter_shipping_amount(
    *, postal_code: str, weight_grams: int, cod: bool = False
) -> Decimal | None:
    """An enabled carrier adapter's quote for this parcel, or None.

    The checkout hybrid (F2): the first enabled adapter that can service
    the pincode prices the delivery; any refusal, unserviceability or
    carrier outage answers None so the caller keeps the static DB rate --
    checkout never fails for a shipping quote. With no adapter enabled
    this is a strict no-op, keeping the default path byte-identical.
    """
    for adapter in get_shipping_adapters():
        # Parity with the booking hook: an adapter with no active provider
        # row can never book, so its quote must never price an order.
        code = getattr(adapter, "code", None)
        if (
            not code
            or not ShippingProvider.objects.filter(code=code, is_active=True).exists()
        ):
            logger.info(
                "Shipping adapter %r has no active provider row; static rate stands",
                code,
            )
            continue
        try:
            serviceability = adapter.check_serviceability(
                postal_code, weight_grams, cod=cod
            )
            if not serviceability.serviceable:
                logger.info(
                    "Shipping adapter %r cannot service %s; static rate stands",
                    getattr(adapter, "code", None),
                    postal_code,
                )
                continue
            if cod and not serviceability.cod_available:
                logger.info(
                    "Shipping adapter %r offers no COD for %s; static rate stands",
                    getattr(adapter, "code", None),
                    postal_code,
                )
                continue
            quote = adapter.quote(postal_code, weight_grams, cod=cod)
            # Quantized inside the try: a garbage price from a misbehaving
            # adapter falls back to the static rate, never a 500 here.
            # quantize() accepts NaN silently, so finiteness is checked too.
            amount: Decimal = quantize_money(quote.price)
            if not amount.is_finite():
                raise ValueError(f"adapter returned non-finite price {quote.price!r}")
            return amount
        except ShippingProviderUnavailable:
            logger.warning(
                "Shipping adapter %r unreachable for %s; static rate stands",
                getattr(adapter, "code", None),
                postal_code,
                exc_info=True,
            )
            continue
        except Exception:
            logger.exception(
                "Shipping adapter %r failed to quote %s; static rate stands",
                getattr(adapter, "code", None),
                postal_code,
            )
            continue
    return None


def shipping_options(*, region: str, postal_code: str) -> list[ShippingQuote]:
    """Every method that can serve this destination, cheapest first.

    Each method contributes its own best rate; no merchandise total is accepted
    because the estimate has no cart, so the free-shipping rule applies only at
    checkout.
    """
    if not shipping_configured():
        return []

    rates = _candidate_rates(region=region, postal_code=postal_code)
    if not rates:
        raise ShippingUnavailable(UNSERVICEABLE_MESSAGE)

    quotes = [
        _quote(rate, Decimal("0.00")) for rate in _best_rate_per_method(rates).values()
    ]
    return sorted(quotes, key=lambda quote: (quote.amount, quote.method_code))
