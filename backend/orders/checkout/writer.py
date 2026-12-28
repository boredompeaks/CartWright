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

ORDER_NUMBER_ATTEMPTS = 5


def _current_year():
    return timezone.now().year


def generate_order_number():
    year = _current_year()
    return f"ORD-{year}-{secrets.token_hex(4).upper()}"


def mint_order_reservations(order, lines, user):
    """One stock hold per line; the caller holds the product locks."""
    expires_at = (
        StockReservation.ORDER_LIFETIME_EXPIRY
        if order.payment_method == PAYMENT_METHOD_COD
        else StockReservation.expiry_from_now()
    )
    for line in lines:
        if line.variant_id is not None:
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
    """Insert the order, retrying a lost number or token race in a savepoint."""
    (
        _quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    ) = shipping
    for attempt in range(ORDER_NUMBER_ATTEMPTS):
        candidate = generate_order_number()
        guest_token = secrets.token_urlsafe(32) if user is None else None
        try:
            with transaction.atomic():
                order = Order.objects.create(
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
    OrderStatusEvent.objects.create(
        order=order,
        from_status=None,
        to_status=order.status,
        actor=user,
        trigger=TRIGGER_ORDER_CREATE,
    )


def bind_order_key(order, idempotency_key):
    if idempotency_key is not None:
        order.idempotency_key = idempotency_key
        order.save(update_fields=["idempotency_key"])


def snapshot_order_items(order, cart_items, unit_prices, line_variants=None):
    """Freeze lines at the scanned prices; returns them keyed by cart line id."""
    items_by_key = {}
    for cart_item in cart_items:
        product = cart_item.product
        if line_variants is not None:
            variant = line_variants.get(cart_item.id)
        else:
            variant, _ambiguous = resolve_line_variant(cart_item)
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
