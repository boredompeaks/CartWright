"""The rows a placed order writes; callers own the transaction and locks."""

import secrets
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from common.models import AuditEvent
from products.models import StockReservation

from ..models import Order, OrderItem, OrderStatusEvent
from ..state import PAYMENT_METHOD_COD, TRIGGER_ORDER_CREATE
from .cart_lines import resolve_line_variant

# A checkout still losing the number race after this many attempts fails loudly
# (the whole transaction rolls back) instead of looping forever.
ORDER_NUMBER_ATTEMPTS = 5


def _current_year():
    """The order-number year bucket, the only clock the format depends on."""
    return timezone.now().year


def generate_order_number():
    """Mint a customer-facing order number: a year bucket plus a random suffix
    from ``secrets`` (never ``random``). The unique constraint on
    ``Order.order_number`` remains the concurrency authority."""
    year = _current_year()
    return f"ORD-{year}-{secrets.token_hex(4).upper()}"


def mint_order_reservations(order, lines, user):
    """Mint one hold per order line inside the caller's atomic block, so a
    rollback leaves no hold. The caller has already locked the products and
    enforced available-to-sell, so the mint itself is the serialization
    point's write, not another check."""
    expires_at = (
        StockReservation.ORDER_LIFETIME_EXPIRY
        if order.payment_method == PAYMENT_METHOD_COD
        else StockReservation.expiry_from_now()
    )
    for line in lines:
        if line.variant_id is not None:
            # A stale NULL-variant survivor is this line's hold under its
            # pre-variant key: re-target it, never mint a second hold.
            stale = (
                StockReservation.objects.select_for_update()
                .filter(order=order, product=line.product, variant__isnull=True)
                .first()
            )
            if stale is not None:
                stale.variant = line.variant
                stale.quantity = line.quantity
                stale.expires_at = expires_at
                stale.status = StockReservation.Status.ACTIVE
                stale.save(
                    update_fields=["variant", "quantity", "expires_at", "status"]
                )
                continue
        try:
            # Savepoint: a lost (order, product, variant) mint race rolls back only this
            # insert, leaving the outer transaction usable for the re-target.
            # Post-flip the hold is variant-keyed: it reserves the bought
            # variant's units, not the product's aggregate.
            with transaction.atomic():
                StockReservation.objects.create(
                    product=line.product,
                    variant=line.variant,
                    order=order,
                    owner=user,
                    quantity=line.quantity,
                    expires_at=expires_at,
                )
        except IntegrityError:
            # The (order, product, variant) unique constraint is the
            # authority: a replay re-targets its own line's survivor only.
            reservation = StockReservation.objects.select_for_update().get(
                order=order, product=line.product, variant=line.variant
            )
            reservation.variant = line.variant
            reservation.quantity = line.quantity
            reservation.expires_at = expires_at
            reservation.status = StockReservation.Status.ACTIVE
            reservation.save(
                update_fields=["variant", "quantity", "expires_at", "status"]
            )


def create_order_row(
    user,
    guest_email,
    body,
    coupon,
    discount_amount,
    shipping,
    payment_method,
    tax=None,
):
    """Mint the order row, retrying lost number/token races in savepoints.

    [R-8.4] The order number and, for a guest, the retrieval token are minted
    inside the caller's atomic block, so a rolled-back checkout never burns
    either. Each attempt runs in a savepoint: a lost race (another connection
    committed the same candidate) rolls back only the failed insert and the next
    turn regenerates from committed state. Same-session replays never reach this
    loop -- the dedup guard above returns first.
    """
    (
        _quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    ) = shipping
    for attempt in range(ORDER_NUMBER_ATTEMPTS):
        candidate = generate_order_number()
        # task: T-20261120-006
        # 32 random bytes -> a 43-char URL-safe bearer credential. Regenerated
        # on every attempt, so a unique-token collision retries in the same
        # savepoint that rolls back the failed insert.
        guest_token = secrets.token_urlsafe(32) if user is None else None
        try:
            with transaction.atomic():
                order = Order.objects.create(
                    user=user,
                    # The two-owner constraint: an account row carries
                    # the empty guest_email (never NULL) and no
                    # guest_token; a guest row carries its canonical email
                    # and the freshly minted token.
                    guest_email=guest_email,
                    guest_token=guest_token,
                    full_name=body.get("full_name"),
                    phone=body.get("phone"),
                    address=body.get("address"),
                    city=body.get("city"),
                    state=body.get("state"),
                    pincode=body.get("pincode"),
                    coupon=coupon,
                    # F3: a COD row is born cod_pending (cash promised at the
                    # door); a prepaid row keeps the gateway's pending.
                    payment_method=payment_method,
                    payment_status=(
                        "cod_pending"
                        if payment_method == PAYMENT_METHOD_COD
                        else "pending"
                    ),
                    discount_amount=discount_amount,
                    shipping_method_id=shipping_method_id,
                    shipping_method_code=shipping_method_code,
                    shipping_amount=shipping_amount,
                    total_amount=total_amount,
                    tax_amount=tax.tax_total if tax is not None else Decimal("0.00"),
                    tax_inclusive=tax.inclusive if tax is not None else True,
                    order_number=candidate,
                )
        except IntegrityError:
            # Lost the number (or guest-token) race: a unique constraint
            # rejected the candidate, so the savepoint above rolled the
            # failed insert back and this transaction stays usable for the
            # retry. The bound is a safety net, not the expected path:
            # one retry converges because the collision window is a
            # single insert.
            if attempt == ORDER_NUMBER_ATTEMPTS - 1:
                raise
            continue
        break
    return order


def record_order_status_event(user, order):
    """Open the order's transition trail: none -> pending, in the caller's tx.

    [R-10.12]/[R-10.17] SPEC-10-02: creation is the lifecycle's first
    transition (no source state -> pending), so the audit trail opens
    here — inside the same outer atomic block as the order row, the
    minted number, the snapshots and the key binding. A rolled-back
    checkout leaves no order and no event; the actor is the customer
    who placed the order (NULL for a guest, like StockMovement.created_by).
    """
    OrderStatusEvent.objects.create(
        order=order,
        from_status=None,
        to_status=order.status,
        actor=user,
        trigger=TRIGGER_ORDER_CREATE,
    )


def bind_order_key(order, idempotency_key):
    """Bind the submission key inside the atomic block that minted the order.

    [R-9.3.14] SPEC-9-01: bind the submission key to the freshly
    minted order inside this same transaction, so a later replay's
    probe above finds it and collapses. The write is an UPDATE of the
    row this transaction just created, after the probe proved no
    committed order holds (owner, key) and with the user-row (account) or
    cart-row (guest) lock excluding a concurrent keyed writer on the same
    session -- so the unique constraint cannot reject here on that path.
    """
    if idempotency_key is not None:
        order.idempotency_key = idempotency_key
        order.save(update_fields=["idempotency_key"])


def snapshot_order_items(order, cart_items, unit_prices, line_variants=None):
    """Freeze each cart line onto the order as an OrderItem row.

    Inventory, coupon usage, and cart cleanup occur only after the payment
    provider confirms this specific order, so creation snapshots what was
    bought without touching any of them.

    task: T-20261206-002
    The frozen price is the same variant-derived public price the checkout
    total used; a named cart variant is frozen as the line's identity.

    task: T-20261210-006
    ``unit_prices`` is the scan's resolved price per cart line: the line is
    frozen at the price the total charged, even if the catalogue moved
    between the scan and this snapshot.

    Returns the created rows keyed by the cart line id (as a string, the tax
    quote's line key), so the tax snapshot can attach to them.
    """
    items_by_key = {}
    for cart_item in cart_items:
        product = cart_item.product
        if line_variants is not None:
            variant = line_variants.get(cart_item.id)
        else:
            variant, _ambiguous = resolve_line_variant(cart_item)
        # Display snapshots follow the variant the customer NAMED; the FK
        # follows the resolved authority. A legacy line resolved to a
        # sole variant keeps the legacy display (empty sku, product
        # name), so backfilled products render exactly as before.
        named_variant = cart_item.variant
        quantity = cart_item.quantity

        price = unit_prices[cart_item.id]

        item_subtotal = price * quantity

        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            # A legacy product-only line keeps the empty sku and the product
            # name; a variant-selected line freezes the variant it bought.
            sku=named_variant.sku if named_variant is not None else "",
            variant_name=(
                named_variant.name if named_variant is not None else product.name
            ),
            variant=variant,
            price=price,
            quantity=quantity,
            subtotal=item_subtotal,
        )
        items_by_key[str(cart_item.id)] = item
    return items_by_key


def record_order_trail(user, order, cart_items, coupon, shipping):
    """The ORDER_CREATED business-event row.

    [R-7.20] Business-event trail: the order's creation is recorded in
    the same transaction as the order rows, so a rolled-back checkout
    leaves no phantom trail row and a committed order is never
    trail-less.
    """
    shipping_quote = shipping[0]
    shipping_amount = shipping[1]

    AuditEvent.record(
        AuditEvent.EventType.ORDER_CREATED,
        actor=user,
        order=order,
        detail={
            "order_id": order.id,
            "total_amount": str(order.total_amount),
            "coupon": coupon.code if coupon else None,
            "item_count": len(cart_items),
            # [R-1.07] What the order was charged to deliver it, in the
            # same trail row: the delivery charge is money like any other
            # and a reconciliation asks "what did this order cost" of
            # the trail, not only of the order row.
            "shipping_method": shipping_quote.method_code
            if shipping_quote is not None
            else None,
            "shipping_amount": str(shipping_amount),
        },
    )
