"""Order-facing tax seam: lines, quote, frozen snapshot, refund tax."""

from dataclasses import replace
from decimal import ROUND_CEILING, Decimal

from django.conf import settings
from django.db.models import Sum

from common.money import currency_exponent, quantize_money
from tax.policy import (
    InvalidTaxInput,
    TaxableLine,
    TaxDestination,
    TaxNotReconciled,
    allocate_discount,
    cumulative_share,
    quote_tax,
    resolve_place_of_supply,
    tax_share_for_return,
)
from tax.rates import load_policy
from tax.regimes import get_regime

from .models import (
    OrderItem,
    OrderTaxLine,
    Refund,
    RefundRequest,
    RefundRequestStatus,
    ReturnRequestLine,
    ReturnStatus,
)

# Refund idempotency keys that name the items being refunded.
RETURN_KEY_PREFIX = "return-request-"
REQUEST_KEY_PREFIX = "refund-request-"


class TaxUnavailable(Exception):
    """Checkout cannot price tax: surfaced as a 400, never a silent zero."""


class UnknownRegion(TaxUnavailable):
    """The destination state is not one the regime knows."""


def enabled():
    return bool(settings.TAX_POLICY_ENABLED)


def regime_for(code=None):
    try:
        return get_regime(code or settings.TAX_REGIME)
    except KeyError as exc:
        raise TaxUnavailable(str(exc)) from None


def destination_from(body, regime=None):
    """The checkout destination, its region spelled as the regime keys it."""
    region = str(body.get("state") or "")
    if regime is not None:
        region = regime.normalise_region(region)
    return TaxDestination(
        country=settings.TAX_DEFAULT_COUNTRY,
        region=region,
        postal_code=str(body.get("pincode") or ""),
    )


def resolve_policy(
    *,
    body,
    lines,
    currency,
    as_of=None,
    customer_tax_id="",
    customer_jurisdiction="",
    regime=None,
):
    """Resolve the effective policy for this order (a plain read, pre-lock)."""
    destination = destination_from(body, regime)
    if regime is not None and not regime.accepts_region(destination.region):
        raise UnknownRegion(f"unknown state {destination.region!r}")
    place = resolve_place_of_supply(
        destination,
        seller_jurisdiction=settings.TAX_SELLER_JURISDICTION,
        lines=lines,
        customer_tax_id=customer_tax_id,
        customer_jurisdiction=customer_jurisdiction,
    )
    policy = load_policy(
        place_of_supply=place,
        currency=currency,
        as_of=as_of,
        regime=None,
    )
    # Snapshot the RESOLVED place, not the row's match scope ("IN" or ""):
    # a historical order must say where it was actually taxed.
    return replace(policy, place_of_supply=place)


def taxable_lines(*, cart_items, unit_prices, line_variants, regime):
    """One value line per cart line, with the regime's tax code and HSN."""
    lines = []
    for cart_item in cart_items:
        variant = (
            line_variants.get(cart_item.id) if line_variants is not None else None
        ) or cart_item.variant
        product = cart_item.product
        lines.append(
            TaxableLine(
                key=str(cart_item.id),
                tax_code=regime.resolve_tax_code(
                    product_tax_code=getattr(product, "tax_code", ""),
                    variant_tax_code=getattr(variant, "tax_code", ""),
                ),
                unit_price=unit_prices[cart_item.id],
                quantity=cart_item.quantity,
                hsn_code=regime.resolve_hsn_code(
                    product_hsn_code=getattr(product, "hsn_code", ""),
                    variant_hsn_code=getattr(variant, "hsn_code", ""),
                ),
            )
        )
    return tuple(lines)


def quote_order_tax(*, policy, lines, discount_amount, shipping_amount):
    """Allocate the order discount pro-rata, then quote the tax."""
    lines = tuple(lines)
    shares = allocate_discount(lines, discount_amount, currency=policy.currency)
    allocated = tuple(replace(line, discount_share=shares[line.key]) for line in lines)
    quote = quote_tax(policy=policy, lines=allocated, shipping_amount=shipping_amount)
    _refuse_partial_rate(policy, quote)
    return quote


def _refuse_partial_rate(policy, quote):
    if not policy.regime:
        return
    regime = regime_for(policy.regime)
    kinds: dict[tuple, set] = {}
    for line in quote.lines:
        kinds.setdefault((line.line_key, line.is_shipping), set()).add(line.tax_kind)
    for present in kinds.values():
        missing = regime.missing_components(present)
        if missing:
            raise TaxUnavailable(f"policy {policy.code} lacks " + ", ".join(missing))
        clash = regime.conflicting_components(present)
        if clash:
            raise TaxUnavailable(f"policy {policy.code} stacks " + ", ".join(clash))


def record_tax_snapshot(*, order, quote, items_by_key, customer_tax_id=""):
    """Write the snapshot and per-item totals inside the checkout transaction."""
    per_item: dict[int, Decimal] = {}
    rows = []
    for line in quote.lines:
        order_item = None if line.is_shipping else items_by_key.get(line.line_key)
        rows.append(
            OrderTaxLine(
                order=order,
                order_item=order_item,
                tax_kind=line.tax_kind,
                jurisdiction=line.jurisdiction,
                rate=line.rate,
                taxable_base=line.base,
                tax_amount=line.amount,
                currency=quote.currency,
                inclusive=line.inclusive,
                reverse_charge=line.reverse_charge,
                exemption_reason=line.exemption_reason,
                tax_code=line.tax_code,
                hsn_code=line.hsn_code,
                place_of_supply=quote.place_of_supply,
                customer_tax_id=customer_tax_id,
                policy_code=quote.policy_code,
                policy_version=quote.policy_version,
            )
        )
        if order_item is not None:
            per_item[order_item.pk] = (
                per_item.get(order_item.pk, Decimal("0.00")) + line.amount
            )
    OrderTaxLine.objects.bulk_create(rows)
    for item_pk, amount in per_item.items():
        OrderItem.objects.filter(pk=item_pk).update(tax_amount=amount)


def assert_order_tax_reconciles(order):
    """Raise :class:`TaxNotReconciled` unless snapshot, items and totals agree."""
    snapshot = order.tax_lines.aggregate(total=Sum("tax_amount"))["total"] or Decimal(
        "0.00"
    )
    if snapshot != order.tax_amount:
        raise TaxNotReconciled(
            f"order #{order.pk} tax snapshot {snapshot} != tax_amount "
            f"{order.tax_amount}"
        )
    merchandise = (
        order.items.aggregate(total=Sum("subtotal"))["total"] or Decimal("0.00")
    ) - order.discount_amount
    exclusive_tax = order.tax_lines.filter(inclusive=False).aggregate(
        total=Sum("tax_amount")
    )["total"] or Decimal("0.00")
    expected = merchandise + order.shipping_amount + exclusive_tax
    if expected != order.total_amount:
        raise TaxNotReconciled(
            f"order #{order.pk} lines reconcile to {expected}, not {order.total_amount}"
        )
    per_item = {
        row["order_item_id"]: row["total"]
        for row in order.tax_lines.filter(order_item__isnull=False)
        .values("order_item_id")
        .annotate(total=Sum("tax_amount"))
    }
    for item in order.items.all():
        item_expected = per_item.get(item.pk, Decimal("0.00"))
        if item.tax_amount != item_expected:
            raise TaxNotReconciled(
                f"order #{order.pk} item #{item.pk} tax {item.tax_amount} != "
                f"snapshot {item_expected}"
            )


def refund_tax_share(*, order, lines, prior_by_item=None):
    """The exclusive tax to add to a partial return's refund amount."""
    if not order.tax_amount:
        return Decimal("0.00")
    snapshot = list(order.tax_lines.all())
    prior_by_item = prior_by_item or {}
    total = Decimal("0.00")
    for line in lines:
        total += tax_share_for_return(
            snapshot,
            line.order_item,
            line.quantity_returned,
            prior_quantity_returned=prior_by_item.get(line.order_item_id, 0),
        )
    return total


def refund_tax_portion(order, refund):
    """The tax ``refund`` returns; the caller holds the Order lock.

    Named items return their frozen share, other refunds the cumulative pro-rata
    share; either is held between what this amount can contain and what the
    amount still unrefunded cannot, so the last refund takes exactly the rest.
    """
    if not order.tax_amount:
        return Decimal("0.00")
    others = (
        Refund.objects.filter(order=order, status=Refund.Status.PROCESSED)
        .exclude(pk=refund.pk)
        .aggregate(amount=Sum("amount"), tax=Sum("tax_amount"))
    )
    prior_amount = others["amount"] or Decimal("0.00")
    prior_tax = others["tax"] or Decimal("0.00")
    left = max(order.tax_amount - prior_tax, Decimal("0.00"))
    share = _named_items_tax(order, refund.idempotency_key or "")
    if share is None:
        share = (
            quantize_money(
                order.tax_amount * (prior_amount + refund.amount) / order.total_amount,
                order.currency,
            )
            - prior_tax
        )
    fraction = _max_tax_fraction(order)
    unrefunded = max(order.total_amount - prior_amount - refund.amount, Decimal("0"))
    ceiling = min(left, _containable(refund.amount, fraction, order.currency))
    floor = left - _containable(unrefunded, fraction, order.currency)
    return max(min(share, ceiling), floor, Decimal("0.00"))


def _max_tax_fraction(order):
    """The largest share of a paid amount that can be tax on this order."""
    top = (
        order.tax_lines.filter(tax_amount__gt=0)
        .values("order_item_id")
        .annotate(total_rate=Sum("rate"))
        .order_by("-total_rate")
        .first()
    )
    rate = top["total_rate"] if top else Decimal("0")
    return max(rate / (100 + rate), order.tax_amount / order.total_amount)


def _containable(amount, fraction, currency):
    quantum = Decimal(1).scaleb(-currency_exponent(currency))
    return (amount * fraction).quantize(quantum, rounding=ROUND_CEILING)


def _named_items_tax(order, key):
    """Frozen tax of the items ``key``'s return or request names, else None."""
    for prefix in (RETURN_KEY_PREFIX, REQUEST_KEY_PREFIX):
        pk = key.removeprefix(prefix)
        if pk != key and pk.isdecimal():
            break
    else:
        return None
    if prefix == REQUEST_KEY_PREFIX:
        requests = RefundRequest.objects.filter(order=order)
        request = requests.filter(pk=pk).first()
        if request is None or not request.items:
            return None
        named = set(request.items)
        for earlier in requests.filter(status=RefundRequestStatus.APPROVED).exclude(
            pk=pk
        ):
            named -= set(earlier.items)
        rows = order.items.filter(pk__in=named)
        return rows.aggregate(total=Sum("tax_amount"))["total"] or Decimal("0.00")
    returned = ReturnRequestLine.objects.filter(return_request__order=order)
    lines = list(returned.filter(return_request_id=pk).select_related("order_item"))
    if not lines:
        return None
    prior = dict(
        returned.filter(return_request_id__lt=pk)
        .exclude(return_request__status=ReturnStatus.REJECTED)
        .values_list("order_item_id")
        .annotate(total=Sum("quantity_returned"))
    )
    return sum(
        (
            cumulative_share(
                line.order_item.tax_amount,
                prior.get(line.order_item_id, 0),
                line.quantity_returned,
                line.order_item.quantity,
                order.currency,
            )
            for line in lines
        ),
        Decimal("0.00"),
    )


__all__ = [
    "InvalidTaxInput",
    "TaxUnavailable",
    "UnknownRegion",
    "assert_order_tax_reconciles",
    "destination_from",
    "enabled",
    "quote_order_tax",
    "record_tax_snapshot",
    "refund_tax_portion",
    "refund_tax_share",
    "regime_for",
    "resolve_policy",
    "taxable_lines",
]
