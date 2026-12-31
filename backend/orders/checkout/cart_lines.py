"""The cart a checkout buys: resolution, line pricing and line refusals."""

from decimal import Decimal

from rest_framework import status
from rest_framework.response import Response

from cart.services import resolve_cart
from common.error_codes import ErrorCode
from common.errors import error_response


def resolve_checkout_cart(request):
    """``(cart, items, refusal)`` under the cart endpoints' ownership rule (D-04a/D-07).

    A signed-in customer checks out the account cart. ``create=False`` keeps the
    404 instead of minting an empty cart."""
    cart = resolve_cart(request, create=False)

    if cart is None:
        return (
            None,
            None,
            Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND),
        )

    cart_items = cart.items.select_related("product", "variant").all()

    if not cart_items.exists():
        return (
            cart,
            cart_items,
            Response({"error": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST),
        )

    return cart, cart_items, None


def cart_snapshot_changed(cart, cart_items, coupon_id):
    """Whether the locked cart differs from what was read before the lock.

    A capture may clear or reprice lines while we wait, and the coupon endpoints
    write under this same lock, so lines and coupon are both compared. Sorted,
    because neither queryset is ordered."""
    if cart.coupon_id != coupon_id:
        return True
    locked_lines = sorted(
        cart.items.values_list("id", "product_id", "variant_id", "quantity")
    )
    snapshot_lines = sorted(
        (item.id, item.product_id, item.variant_id, item.quantity)
        for item in cart_items
    )
    return locked_lines != snapshot_lines


def public_unit_price(product, variant=None):
    """The price of a line, or None when it is not sellable.

    A named variant charges its own price, never a sibling's minimum. A legacy
    line reads the active-variant minimum, as ``ProductSerializer.get_price``
    does. No variant row, or no positive price, is refused, never charged 0
    (#108/#130 slice E)."""
    if variant is not None:
        prices = [variant.price]
    else:
        prices = [row.price for row in product.variants.all() if row.is_active]
    return min(
        (price for price in prices if price is not None and price > 0), default=None
    )


def resolve_line_variant(cart_item):
    """``(variant, ambiguous)``. A legacy line resolves only to a sole active variant
    (the #121 backfill shape); several active variants leave it ambiguous."""
    if cart_item.variant_id is not None:
        return cart_item.variant, False
    rows = list(cart_item.product.variants.all())
    if not rows:
        return None, False
    active = [row for row in rows if row.is_active]
    if len(active) == 1:
        return active[0], False
    if not active:
        return None, False
    return None, True


def _cart_line_variant_unavailable(cart_item):
    """True for a retired or foreign variant: the cart row can outlive it while the
    parent product stays on sale through another."""
    variant = cart_item.variant
    if variant is None:
        return False
    return variant.product_id != cart_item.product_id or not variant.is_active


def scan_cart_lines(cart_items):
    """Delisted products, short lines, subtotal, per-line price and variant, and shape.

    SPEC-6-01: stock can drop after add-to-cart. The gate is advisory on raw
    on-hand; authoritative ATS is decided under product locks, so an unlocked holds
    read is never a second authority.

    MERCHANT-DELIST: a delisted line refuses the whole checkout (skipping it would
    charge for a cart nobody submitted) and stays in the cart for the customer to
    remove. A retired variant is refused the same way.

    The price and variant are returned so the order snapshots what was charged,
    never a second read that a catalogue edit could move."""
    unavailable = []

    delisted = []

    subtotal_amount = Decimal("0.00")
    unit_prices = {}
    line_variants = {}
    named_variant_products: set[int] = set()
    legacy_products: set[int] = set()
    has_ambiguous_line = False

    for cart_item in cart_items:
        product = cart_item.product

        if cart_item.variant_id is not None:
            named_variant_products.add(cart_item.product_id)
        else:
            legacy_products.add(cart_item.product_id)

        resolved_variant, ambiguous = resolve_line_variant(cart_item)
        has_ambiguous_line = has_ambiguous_line or ambiguous
        line_variants[cart_item.id] = resolved_variant

        if not product.is_active:
            delisted.append(product)
            continue

        if _cart_line_variant_unavailable(cart_item):
            delisted.append(product)
            continue

        # One resolved variant gives both price and identity: a second read could charge
        # a sibling's price for the reserved variant.
        price = public_unit_price(product, resolved_variant)
        if price is None:
            delisted.append(product)
            continue

        # The bought variant, or the active sum for an ambiguous line (refused
        # below on cart shape).
        on_hand = (
            resolved_variant.stock
            if resolved_variant is not None
            else product.sellable_stock()
        )
        if cart_item.quantity > on_hand:
            unavailable.append(
                {
                    "name": product.name,
                    "requested": cart_item.quantity,
                    "available": on_hand,
                }
            )

        subtotal_amount += price * cart_item.quantity
        unit_prices[cart_item.id] = price

    # #187-F7: one product must not mix variant and legacy lines, which would share
    # one stock authority and hold key. Different products may mix.
    shape_rejection = None
    if named_variant_products & legacy_products:
        shape_rejection = "mixed"
    elif has_ambiguous_line:
        shape_rejection = "ambiguous"

    return (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    )


def cart_line_rejection(delisted, unavailable, shape_rejection=None):
    """Shape first (such a cart cannot be priced line by line), then delisted (no
    quantity fixes it), then short stock."""
    if shape_rejection == "mixed":
        return Response(
            {
                "error": "Cart contains both variant-selected and legacy "
                "items; remove the legacy items to continue."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if shape_rejection == "ambiguous":
        return Response(
            {
                "error": "An item in the cart does not name a variant; "
                "remove and re-add it to continue."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if delisted:
        # The cart queryset is unordered; a stable body lets clients match entries.
        delisted.sort(key=lambda product: product.id)
        names = ", ".join(f'"{product.name}"' for product in delisted)
        if len(delisted) == 1:
            action = "Remove the item from the cart to continue."
        else:
            action = "Remove these items from the cart to continue."
        return error_response(
            ErrorCode.ITEM_UNAVAILABLE,
            f"No longer available for purchase: {names}. {action}",
            status.HTTP_400_BAD_REQUEST,
            details={
                "products": [
                    {"id": product.id, "name": product.name} for product in delisted
                ]
            },
        )

    if unavailable:
        details = ", ".join(
            f'"{item["name"]}" (requested {item["requested"]}, '
            f"only {item['available']} in stock)"
            for item in unavailable
        )

        if len(unavailable) == 1:
            action = "Reduce the quantity or remove the item to continue."
        else:
            action = "Reduce the quantity or remove these items to continue."

        return error_response(
            ErrorCode.OUT_OF_STOCK,
            f"Not enough stock for {details}. {action}",
            status.HTTP_400_BAD_REQUEST,
            details={"products": unavailable},
        )

    return None
