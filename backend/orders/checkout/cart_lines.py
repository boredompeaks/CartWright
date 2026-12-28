"""The cart a checkout buys: resolution, line pricing and line refusals."""

from decimal import Decimal

from rest_framework import status
from rest_framework.response import Response

from cart.services import resolve_cart


def resolve_checkout_cart(request):
    """``(cart, items, refusal)`` under the cart endpoints' ownership rule."""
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
    """Whether the locked cart differs from the lines and coupon read before the lock."""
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
    """The catalogue price of a line, or None when the product has no sellable price."""
    if variant is not None:
        return variant.price
    variants = list(product.variants.all())
    prices = [
        variant.price
        for variant in variants
        if variant.is_active and variant.price is not None
    ]
    if prices:
        return min(prices)
    if not variants:
        return product.price
    return None


def resolve_line_variant(cart_item):
    """``(variant, ambiguous)``; a legacy line resolves only to a sole active variant."""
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
    """A retired or foreign variant makes the line unbuyable."""
    variant = cart_item.variant
    if variant is None:
        return False
    return variant.product_id != cart_item.product_id or not variant.is_active


def scan_cart_lines(cart_items):
    """Advisory scan of the lines. Stock is authoritative only under the product locks."""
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

        price = public_unit_price(product, resolved_variant)
        if price is None:
            delisted.append(product)
            continue

        if resolved_variant is not None:
            on_hand = resolved_variant.stock
        elif ambiguous:
            on_hand = product.sellable_stock()
        else:
            on_hand = product.stock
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
    """The 400 for the scan: cart shape first, then delisted, then short stock."""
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
        delisted.sort(key=lambda product: product.id)
        names = ", ".join(f'"{product.name}"' for product in delisted)
        if len(delisted) == 1:
            action = "Remove the item from the cart to continue."
        else:
            action = "Remove these items from the cart to continue."
        return Response(
            {
                "error": f"No longer available for purchase: {names}. {action}",
                "products": [
                    {"id": product.id, "name": product.name} for product in delisted
                ],
            },
            status=status.HTTP_400_BAD_REQUEST,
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

        return Response(
            {
                "error": f"Not enough stock for {details}. {action}",
                "products": unavailable,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    return None
