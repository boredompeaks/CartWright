"""Build the parcel a carrier booking carries, from the order's own lines."""

from django.conf import settings

from common.money import quantize_money
from orders.state import PAYMENT_METHOD_COD

from .provider import Parcel

# Dimensions deliberately stay a single settings default in v1: the catalogue
# has no per-product dimensions, and inventing them per line would multiply
# parcel splits this seam does not model yet (one order = one parcel here).


def _line_unit_weight(item):
    """One unit's grams: variant override, then product, then the setting.

    task: PR212-delta1 -- a stored 0/negative is unset, not a 0 g parcel.
    """
    variant = getattr(item, "variant", None)
    if variant is not None and (variant.weight_grams or 0) > 0:
        return variant.weight_grams
    product = getattr(item, "product", None)
    if product is not None and (product.weight_grams or 0) > 0:
        return product.weight_grams
    return settings.SHIPPING_DEFAULT_WEIGHT_GRAMS


def lines_weight_grams(items):
    """Total grams over order/cart lines through the same fallback chain."""
    return sum(_line_unit_weight(item) * item.quantity for item in items)


def build_parcel(order):
    """The parcel for ``order``: summed line weights over the fallback chain.

    COD orders carry a collectable snapshot of the (quantized) order total,
    validated by the core helper at booking time; prepaid parcels carry none.
    """
    items = order.items.select_related("product", "variant")
    weight_grams = lines_weight_grams(items)
    cod_amount = None
    if order.payment_method == PAYMENT_METHOD_COD:
        cod_amount = quantize_money(order.total_amount)
    return Parcel(
        weight_grams=weight_grams,
        dimensions_cm=tuple(settings.SHIPPING_DEFAULT_DIMENSIONS_CM),
        cod_amount=cod_amount,
    )
