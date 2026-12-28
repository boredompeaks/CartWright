"""The cart a checkout buys: resolution, line pricing and line refusals."""

from decimal import Decimal

from rest_framework import status
from rest_framework.response import Response

from cart.services import resolve_cart


def resolve_checkout_cart(request):
    """The caller's cart and lines, or the refusal response that ends the view.

    D-04a/D-07: the SAME ownership rule the cart endpoints use. A customer
    who signed in checks out their ACCOUNT cart; a legacy guest order read
    stays scoped to the caller's session cart. create=False keeps the
    documented "Cart not found" 404 instead of minting an empty cart.
    """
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
    """Whether the locked cart no longer holds what was read before it.

    ``cart_items`` is the evaluated pre-lock snapshot and ``coupon_id`` its
    coupon; a capture may have cleared or repriced the lines while this
    request waited, and the coupon endpoints apply/remove a coupon under the
    same cart-row lock. Item lines are the priced merchandise and the coupon
    is the priced discount, so both are part of the snapshot. Compared as
    sorted tuples because neither queryset carries an explicit order.
    """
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
    """The price charged for one cart line.

    task: T-20261206-002; #108/#130 slice E
    A line naming a variant is charged that variant's own price — what
    the catalogue shows for the bought variant — never the legacy
    ``Product.price`` column and never another variant's minimum. A
    legacy line reads the same active-variant minimum as
    ``ProductSerializer.get_price``. A product with no variant row at all
    is the pre-variant legacy shape and keeps its column price; a variant
    (or product) whose rows expose no price has no public price and is
    not sellable.
    """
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
    """The variant a cart line buys, or None for the legacy column path.

    A named variant is authoritative as-is. A legacy line resolves only
    when the product has exactly one active variant (the #121 backfill
    shape); zero variant rows keep the legacy column, and multiple
    active variants leave the line ambiguous (the scan refuses it).
    Returns ``(variant, ambiguous)``.
    """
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
    """True when the line names a retired or foreign variant.

    task: T-20261206-002
    A cart row may outlive the variant it was added for. The parent product can
    still be on sale through another variant, so the line itself must be
    refused; a legacy line with no variant keeps the product-level answer.
    """
    variant = cart_item.variant
    if variant is None:
        return False
    return variant.product_id != cart_item.product_id or not variant.is_active


def scan_cart_lines(cart_items):
    """Collect delisted products, short lines and the merchandise subtotal.

    SPEC-6-01 [6.2.22]: a cart line that outlasted its stock (stock can
    drop after the item was added) must not become an order the customer
    can pay for. This gate is advisory and read-only, and deliberately
    reads raw on-hand only: the canonical ATS figure (net of holds and
    safety stock) is decided under product row locks inside the creation
    block, with the capture writer as the late-capture backstop. An
    advisory 400 here still catches a line whose quantity exceeds physical
    stock without making an unlocked holds read a second authority.

    MERCHANT-DELIST: a line whose product was taken off sale after it was
    added is not buyable at ANY quantity, so it is collected for its own
    refusal rather than the stock gate -- fixing the quantity can never fix
    it. The whole checkout is refused (never a silent skip of the line,
    which would charge the customer for a cart they did not submit), and the
    line itself is deliberately left in the cart: removal is the customer's
    call -- they see the line and the refusal names it -- and a relist makes
    the line buyable again without the customer having to rebuild the cart.

    task: T-20261206-002
    A retired variant gets the same uniform refusal as a delisted product.
    The subtotal uses the public variant-derived price, so the order total,
    coupon math, and the OrderItem snapshots cannot disagree with the
    catalogue/cart price.

    task: T-20261210-006
    The resolved unit price per cart line is returned beside the subtotal
    so the order writer snapshots the price this scan charged at, never a
    second read that a mid-checkout catalogue edit could move.

    #108/#130 slice E: the resolved variant per line is returned beside
    the price for the same reason (snapshot/mint never re-resolve), plus
    a cart-shape verdict: ``mixed`` when variant-named and legacy lines
    share a *product* in the cart (#187-F7), ``ambiguous`` when a legacy
    line cannot resolve to a sole active variant.
    """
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

        # The resolved variant supplies BOTH price and order identity:
        # a second catalogue read here could charge a sibling's price
        # for the reserved variant if the catalogue moved mid-scan.
        # A legacy line with no resolution charges the product's
        # displayed (active-variant-minimum) price.
        price = public_unit_price(product, resolved_variant)
        if price is None:
            delisted.append(product)
            continue

        # Advisory on-hand for the bought variant (post-flip authority);
        # the legacy column only for a variant-less product.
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

    # Cart shape (#108/#130 slice E, #187-F7): a *product* is either
    # variant-selected throughout or legacy throughout — never both for
    # the same product, whose lines would resolve onto one stock
    # authority and one hold key. Different products may mix freely:
    # each line already resolved its own price and variant above, and
    # lock_available_products enforces ATS per (product, variant), so a
    # zero-variant product's legacy line beside another product's
    # variant line is priceable and reservable line-by-line. A legacy
    # line on a multi-variant product still cannot resolve at all. Both
    # refusals are deterministic and precede any money math answer.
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
    """The 400 for a bad cart shape, delisted products or short lines.

    The shape refusal (#108/#130 slice E, #187-F7) takes precedence over
    both: a same-product mixed cart, or a legacy line that cannot
    resolve, cannot be priced line-by-line at all, so neither the
    delist nor the stock advice is well-defined. The delist
    refusal takes precedence over the stock one: a line that is
    not for sale is unfixable by quantity, so telling the customer to
    "reduce the quantity" first would be wrong advice.
    """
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
        # Sorted by pk: the cart queryset carries no ORDER BY, and a
        # deterministic body (same names, same order, every retry) is what
        # lets a client reliably match refusal entries to cart lines.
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
