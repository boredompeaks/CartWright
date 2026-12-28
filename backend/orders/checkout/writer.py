"""The rows a placed order writes. Callers own the transaction and locks."""

import secrets
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from common.models import AuditEvent
from products.models import StockReservation

from ..models import Order, OrderItem, OrderStatusEvent
from ..state import PAYMENT_METHOD_COD, TRIGGER_ORDER_CREATE
from .cart_lines import resolve_line_variant

# Past this many lost number races the checkout fails loudly and rolls back.
ORDER_NUMBER_ATTEMPTS = 5


def _current_year():
    return timezone.now().year


def generate_order_number():
    """Year plus a ``secrets`` suffix (never ``random``). The unique constraint is the
    concurrency authority."""
    year = _current_year()
    return f"ORD-{year}-{secrets.token_hex(4).upper()}"


def mint_order_reservations(order, lines, user):
    """One hold per line, inside the caller's atomic block. The caller holds the product
    locks and has enforced ATS, so this write is not another check."""
    expires_at = (
        StockReservation.ORDER_LIFETIME_EXPIRY
        if order.payment_method == PAYMENT_METHOD_COD
        else StockReservation.expiry_from_now()
    )
    for line in lines:
        if line.variant_id is not None:
            # A stale NULL-variant hold is this line's pre-variant key: re-target it, never
            # mint a second.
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
        # Savepoint: a lost (order, product, variant) race rolls back only this insert.
        # The unique constraint is the authority and a replay re-targets its survivor.
        try:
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
    """Insert the order, minting number and guest token inside the caller's block so a
    rollback burns neither [R-8.4]. A lost race rolls back one savepoint and retries."""
    (
        _quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    ) = shipping
    for attempt in range(ORDER_NUMBER_ATTEMPTS):
        candidate = generate_order_number()
        # 256-bit bearer credential, regenerated on every attempt.
        guest_token = secrets.token_urlsafe(32) if user is None else None
        try:
            with transaction.atomic():
                order = Order.objects.create(
                    # Two-owner constraint: account rows have an empty (never NULL) guest_email and no
                    # token; guest rows have both.
                    user=user,
                    guest_email=guest_email,
                    guest_token=guest_token,
                    full_name=body.get("full_name"),
                    phone=body.get("phone"),
                    address=body.get("address"),
                    city=body.get("city"),
                    state=body.get("state"),
                    pincode=body.get("pincode"),
                    coupon=coupon,
                    # A COD row is born cod_pending.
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
            if attempt == ORDER_NUMBER_ATTEMPTS - 1:
                raise
            continue
        break
    return order


def record_order_status_event(user, order):
    """[R-10.12] none -> pending, in the order's transaction, so a rollback leaves no
    event. A guest's actor is NULL."""
    OrderStatusEvent.objects.create(
        order=order,
        from_status=None,
        to_status=order.status,
        actor=user,
        trigger=TRIGGER_ORDER_CREATE,
    )


def bind_order_key(order, idempotency_key):
    """[R-9.3.14] Bound in the minting transaction. The probe already ran under the user
    (account) or cart (guest) lock, so the constraint cannot reject there."""
    if idempotency_key is not None:
        order.idempotency_key = idempotency_key
        order.save(update_fields=["idempotency_key"])


def snapshot_order_items(order, cart_items, unit_prices, line_variants=None):
    """Freeze lines at the scanned prices; no stock, coupon or cart effect until
    capture. Returns rows keyed by cart line id (the tax quote's line key)."""
    items_by_key = {}
    for cart_item in cart_items:
        product = cart_item.product
        if line_variants is not None:
            variant = line_variants.get(cart_item.id)
        else:
            variant, _ambiguous = resolve_line_variant(cart_item)
        # Display follows the variant the customer named, the FK the resolved one, so
        # backfilled products render as before.
        named_variant = cart_item.variant
        quantity = cart_item.quantity

        price = unit_prices[cart_item.id]

        item_subtotal = price * quantity

        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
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
    """[R-7.20] ORDER_CREATED in the order's transaction: no phantom row, no trail-less
    order."""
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
            "shipping_method": shipping_quote.method_code
            if shipping_quote is not None
            else None,
            "shipping_amount": str(shipping_amount),
        },
    )
