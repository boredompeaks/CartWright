"""Order-facing tax seam: build the lines, quote, freeze the snapshot.

Kept out of the view so checkout reads as one call and the refund path can
share the snapshot rule. ``tax.policy`` owns the arithmetic; this module owns
the order rows.
"""

from dataclasses import replace
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum

from tax.policy import (
    InvalidTaxInput,
    TaxableLine,
    TaxDestination,
    TaxNotReconciled,
    allocate_discount,
    quote_tax,
    resolve_place_of_supply,
    tax_share_for_return,
)
from tax.rates import load_policy
from tax.regimes import get_regime

from .models import OrderItem, OrderTaxLine


class TaxUnavailable(Exception):
    """Checkout cannot price tax: surfaced as a 400, never a silent zero."""


def enabled():
    return bool(settings.TAX_POLICY_ENABLED)


def regime_for(code=None):
    try:
        return get_regime(code or settings.TAX_REGIME)
    except KeyError as exc:
        raise TaxUnavailable(str(exc)) from None


def destination_from(body, regime=None):
    """The destination fields checkout already validated.

    The region is passed through the regime's own normaliser: a GST table is
    keyed by state code (``KA``) while the address is free text
    (``Karnataka``); the base regime keeps the text as entered.
    """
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
    place = resolve_place_of_supply(
        destination_from(body, regime),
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
    """Allocate the order discount pro-rata, then quote the tax.

    The allocation is exact (largest remainder in the currency's minor unit),
    so the discounted bases sum to the merchandise total the order stores.
    """
    lines = tuple(lines)
    shares = allocate_discount(lines, discount_amount, currency=policy.currency)
    allocated = tuple(replace(line, discount_share=shares[line.key]) for line in lines)
    return quote_tax(policy=policy, lines=allocated, shipping_amount=shipping_amount)


def record_tax_snapshot(*, order, quote, items_by_key, customer_tax_id=""):
    """Write the immutable snapshot and its denormalized item copies.

    Runs inside the checkout transaction, after the order rows exist. Each
    snapshot row is one tax component of one line (or of shipping, for a NULL
    order_item); the per-item totals are copied beside ``subtotal`` for display
    and the return refund share, with the snapshot as the authority. The order
    row's own tax columns are written at insert by checkout.
    """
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
    """Fail if the snapshot and the order's money columns disagree.

    Two invariants: the snapshot rows sum to ``Order.tax_amount``, and
    ``sum(item.subtotal) - discount + shipping + (exclusive tax)`` is
    ``Order.total_amount``. Raises :class:`TaxNotReconciled`; checkout calls it
    inside the transaction so a bad quote rolls back whole.
    """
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
    # The per-item copy is a cache of the snapshot: verify EVERY item, so a
    # stale or hand-written tax_amount cannot ride along beside a valid order
    # total (the one-item assertion the gate caught).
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
    """The exclusive tax to add to a partial return's refund basis.

    Reads only the frozen snapshot, never the live policy: a rate edit cannot
    move a historical refund. ``prior_by_item`` is the quantity already
    returned per order item by other non-rejected returns; the share is the
    difference of the ROUNDED cumulative tax before and after this return, so
    splitting one item across returns cannot over-refund by rounding each part
    independently.
    """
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


__all__ = [
    "InvalidTaxInput",
    "TaxUnavailable",
    "assert_order_tax_reconciles",
    "destination_from",
    "enabled",
    "quote_order_tax",
    "record_tax_snapshot",
    "refund_tax_share",
    "regime_for",
    "resolve_policy",
    "taxable_lines",
]
