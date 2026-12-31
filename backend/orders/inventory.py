"""The one place a sale is committed to inventory, shared by the customer callback
and the signed webhook so the two capture paths cannot disagree.

It re-locks order and products (ascending pk, against deadlocks), is idempotent
on the captured-payment state, refuses having written nothing, and takes only
the purchased units out of the cart, after commit."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

# The string FK on Cart.order ("orders.Order") means no import cycle.
from cart.services import consume_sold_lines
from products.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
)

# The retry block lived here; it is a leaf now so orders.refunds can import it
# without importing this module. Re-exported for existing callers/tests.
from ._deadlock import (  # noqa: F401
    _DEADLOCK_CODES,
    SALE_COMMIT_ATTEMPTS,
    _is_deadlock,
    with_deadlock_retries,
)
from .lifecycle import (
    ORDER_SALE_COMMITTED,
    PAYMENT_CAPTURE_HELD,
    LifecycleEvent,
    emit,
)
from .models import Coupon, Order
from .recorded_refunds import _reconcile_after_commit, _reconcile_recorded_refunds
from .state import (
    CAPTURED_SALE_PAYMENT_STATUSES,
    COD_SETTLED_PAYMENT_STATUSES,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_COD,
)

logger = logging.getLogger(__name__)


class StockUnavailable(Exception):
    """Demand exceeds available-to-sell. Raised before any mutation."""

    def __init__(self, product_id, requested, available):
        self.product_id = product_id
        self.requested = requested
        self.available = available
        super().__init__(
            f"product {product_id}: {requested} requested, {available} available"
        )


class CouponUsageExceeded(Exception):
    """The coupon has no capture left. Raised before any mutation."""

    def __init__(self, coupon_id, used_count, usage_limit):
        self.coupon_id = coupon_id
        self.used_count = used_count
        self.usage_limit = usage_limit
        super().__init__(
            f"coupon {coupon_id}: {used_count} of {usage_limit} uses captured"
        )


def coupon_hold_cutoff():
    """Oldest creation still counting as a live prepaid hold. wt38 (#236): COD cash
    lands days later, so a COD hold follows the order lifecycle instead."""
    return timezone.now() - timedelta(seconds=settings.RESERVATION_TTL)


def _pending_coupon_holds(coupon):
    """Orders that can still consume ``coupon``. ``cod_collected`` is already in
    ``used_count`` and ``cod_refused`` released its slot. A cancelled COD order keeps
    ``cod_pending``, so the cancelled exclusion is load-bearing."""
    return (
        Order.objects.filter(coupon_id=coupon.pk)
        .exclude(status="cancelled")
        .exclude(payment_status__in=CAPTURED_SALE_PAYMENT_STATUSES)
        .exclude(payment_status__in=COD_SETTLED_PAYMENT_STATUSES)
    )


def _live_coupon_holds(coupon):
    """Holds consuming a slot now: COD ``cod_pending`` at any age, so the TTL cannot
    free it for a second admission; prepaid only inside the reservation window."""
    return _pending_coupon_holds(coupon).filter(
        Q(payment_status="cod_pending") | Q(created_at__gte=coupon_hold_cutoff())
    )


def coupon_committed_uses(coupon):
    """``used_count`` plus COD redemptions collected at the limit and recorded capped
    (#236): without them a later limit increase hands those slots out twice."""
    used = getattr(coupon, "used_count", 0) or 0
    coupon_id = getattr(coupon, "pk", None)
    if coupon_id is None:
        return used
    capped = Order.objects.filter(
        coupon_id=coupon_id, coupon_capped_at__isnull=False
    ).count()
    return used + capped


def valid_coupon_hold_count(coupon, *, exclude_order=None):
    """Live holds for ``coupon``, optionally excluding one order."""
    holds = _live_coupon_holds(coupon)
    if exclude_order is not None:
        holds = holds.exclude(pk=exclude_order.pk)
    return holds.count()


def coupon_holds_ahead(coupon, order):
    """Holds ranking ahead of ``order``: live before lapsed, then oldest first, which is
    deterministic even if rows over-subscribe the limit. Lapsed orders do not count
    against each other: the first to capture takes the slot."""
    holds = _live_coupon_holds(coupon).exclude(pk=order.pk)
    cutoff = coupon_hold_cutoff()
    order_is_live = (
        getattr(order, "payment_status", None) == "cod_pending"
        or order.created_at >= cutoff
    )
    if order_is_live:
        return holds.filter(
            Q(created_at__lt=order.created_at)
            | Q(created_at=order.created_at, pk__lt=order.pk)
        ).count()
    return holds.count()


def coupon_capture_available(coupon, order):
    """True when ``order`` may take a remaining capture. The one definition shared by
    the callback pre-check and the sale writer."""
    if coupon.usage_limit is None:
        return True
    return (
        coupon_committed_uses(coupon) + coupon_holds_ahead(coupon, order)
        < coupon.usage_limit
    )


def coupon_capture_eligible(coupon, order, *, now=None):
    """Validity window plus capture slot, so payment initiation and the capture writers
    refuse the same coupons."""
    if coupon is None:
        return True
    now = now or timezone.now()
    return (
        coupon.active
        and coupon.valid_from <= now <= coupon.valid_until
        and coupon_capture_available(coupon, order)
    )


def required_quantities(lines):
    """Sum demand per (product, variant), so lines cannot pass one at a time."""
    required: dict[tuple[int, int | None], int] = {}
    for line in lines:
        key = (line.product_id, getattr(line, "variant_id", None))
        required[key] = required.get(key, 0) + line.quantity
    return required


def lock_product_rows(lines):
    """Lock products then variants, id-ascending (docs/conventions.md, "Lock order").

    Products come before shipping rows, so checkout calls this before pricing.
    NO KEY UPDATE, not FOR UPDATE: the FK checks at COMMIT take KEY SHARE on these
    rows and would hit lock_timeout behind FOR UPDATE.
    Returns ``(products_by_id, variants_by_product_id)``."""
    product_ids = {line.product_id for line in lines}
    locked_products = {
        product.id: product
        for product in Product.objects.select_for_update(no_key=True)
        .filter(id__in=product_ids)
        .order_by("id")
    }
    variants_by_product: dict[int, list[ProductVariant]] = {}
    for variant in (
        ProductVariant.objects.select_for_update(no_key=True)
        .filter(product_id__in=product_ids)
        .order_by("id")
    ):
        variants_by_product.setdefault(variant.product_id, []).append(variant)
    return locked_products, variants_by_product


def lock_available_products(lines, *, exclude_order=None):
    """Lock the demanded rows and enforce available-to-sell.

    Returns ``(products_by_id, resolved_variants)``, the latter keyed by
    ``(product_id, variant_id)``. Raises ``StockUnavailable`` before the caller
    mints or converts anything."""
    required = required_quantities(lines)
    product_ids = {product_id for product_id, _variant_id in required}
    # All variants of demanded products are locked, after the products: the aggregate
    # reads every active one, and product -> variant keeps writers deadlock-free.
    locked_products, variants_by_product = lock_product_rows(lines)
    holds = _live_holds(product_ids, exclude_order)
    demanded, resolved_variants = resolve_demand(
        required, locked_products, variants_by_product, holds
    )
    enforce_available(demanded, locked_products, variants_by_product, holds)
    return locked_products, resolved_variants


def _live_holds(product_ids, exclude_order):
    """Unexpired active hold quantities by ``(product_id, variant_id)``."""
    holds_qs = StockReservation.objects.filter(
        product_id__in=product_ids,
        status=StockReservation.Status.ACTIVE,
        expires_at__gt=timezone.now(),
    )
    if exclude_order is not None:
        holds_qs = holds_qs.exclude(order=exclude_order)
    holds: dict[tuple[int, int | None], int] = {}
    for product_id, variant_id, quantity in holds_qs.values_list(
        "product_id", "variant_id", "quantity"
    ):
        key = (product_id, variant_id)
        holds[key] = holds.get(key, 0) + quantity
    return holds


def resolve_demand(required, products, variants_by_product, holds):
    """Map each demand key to a variant, merging keys that land on the same one.

    A variant-less product stays keyed ``(product_id, None)``.
    """
    demanded: dict[tuple[int, int | None], int] = {}
    resolved_variants = {}
    for (product_id, variant_id), wanted in required.items():
        if products.get(product_id) is None:
            raise StockUnavailable(product_id, wanted, 0)
        rows = variants_by_product.get(product_id, [])
        variant = _resolve_variant(product_id, variant_id, wanted, rows, holds)
        target_key = (product_id, None if variant is None else variant.pk)
        resolved_variants[(product_id, variant_id)] = variant
        resolved_variants[target_key] = variant
        demanded[target_key] = demanded.get(target_key, 0) + wanted
    return demanded, resolved_variants


def _resolve_variant(product_id, variant_id, wanted, rows, holds):
    """The variant a line draws on, or None for a variant-less product."""
    if variant_id is not None:
        for row in rows:
            if row.pk == variant_id:
                return row
        raise StockUnavailable(product_id, wanted, 0)
    if not rows:
        return None
    # A legacy line on a one-live-variant product resolves to it (#121 backfill).
    sole = _sole_active(rows)
    if sole is not None:
        return sole
    # A variant-less line on a multi-variant product is reachable only at capture, for
    # orders minted before variants (new checkouts refuse it). Allocate to the first
    # active variant, in id order, that covers it alone.
    free = [
        (row, row.stock - holds.get((product_id, row.pk), 0))
        for row in rows
        if row.is_active
    ]
    for row, available in free:
        if available >= wanted:
            return row
    best = max((available for _row, available in free), default=0)
    raise StockUnavailable(product_id, wanted, best)


def _sole_active(rows):
    active = [row for row in rows if row.is_active]
    return active[0] if len(active) == 1 else None


def _variant_available(variant, rows, holds):
    """Stock net of holds. A variant-less hold belongs to the sole active row."""
    held = holds.get((variant.product_id, variant.pk), 0)
    # PR174-delta1: a NULL hold belongs to the sole ACTIVE variant, never a retired
    # row, which would double-count it in the aggregate.
    if variant.is_active and _sole_active(rows) is not None:
        held += holds.get((variant.product_id, None), 0)
    return variant.stock - held


def enforce_available(demanded, products, variants_by_product, holds):
    """Refuse demand over a variant's stock or over its product's aggregate.

    ``safety_stock`` is product-level: subtracted once, never per variant.
    """
    wanted_by_product: dict[int, int] = {}
    for (product_id, _variant_id), wanted in demanded.items():
        wanted_by_product[product_id] = wanted_by_product.get(product_id, 0) + wanted

    aggregate_checked = set()
    for (product_id, variant_id), wanted in sorted(
        demanded.items(), key=lambda item: (item[0][0], item[0][1] or 0)
    ):
        product = products[product_id]
        if variant_id is None:
            held = holds.get((product_id, None), 0)
            available = product.stock - held - product.safety_stock
            if wanted > available:
                raise StockUnavailable(product_id, wanted, available)
            continue
        rows = variants_by_product.get(product_id, [])
        variant = next(row for row in rows if row.pk == variant_id)
        available = _variant_available(variant, rows, holds)
        if wanted > available:
            raise StockUnavailable(product_id, wanted, available)
        # Safety stock is product-level (#108/#130 slice E assumes the sum of variant ATS
        # covers it): check the aggregate once, on the product's first demanded variant.
        if product_id not in aggregate_checked:
            aggregate_checked.add(product_id)
            _enforce_aggregate(
                product, variant_id, wanted_by_product[product_id], rows, holds
            )


def _enforce_aggregate(product, variant_id, total_wanted, rows, holds):
    available = sum(
        _variant_available(row, rows, holds)
        for row in rows
        if row.is_active or row.pk == variant_id
    )
    if _sole_active(rows) is None:
        available -= holds.get((product.id, None), 0)
    available -= product.safety_stock
    if total_wanted > available:
        raise StockUnavailable(product.id, total_wanted, available)


def restore_cod_holds():
    """Re-arm lapsed holds of open COD orders, logging any shortfall."""
    lapsable = (StockReservation.Status.ACTIVE, StockReservation.Status.EXPIRED)
    open_cod = Order.objects.filter(
        payment_method=PAYMENT_METHOD_COD, payment_status="cod_pending"
    ).exclude(status__in=("cancelled", "delivered"))
    lapsing = StockReservation.objects.filter(
        status__in=lapsable, expires_at__lt=StockReservation.ORDER_LIFETIME_EXPIRY
    )
    order_ids = sorted(
        set(lapsing.filter(order__in=open_cod).values_list("order_id", flat=True))
    )
    restored = 0
    for order_id in order_ids:
        with transaction.atomic():
            # Re-read under the order lock: a cancel or a scan may have ended it.
            order = open_cod.select_for_update().filter(pk=order_id).first()
            if order is None:
                continue
            owned = lapsing.filter(order=order)
            products, variants_by_product = lock_product_rows(list(owned))
            # Read again under the locks: a product delete cascades holds away.
            holds = list(owned.all())
            restored += lapsing.filter(pk__in=[hold.pk for hold in holds]).update(
                status=StockReservation.Status.ACTIVE,
                expires_at=StockReservation.ORDER_LIFETIME_EXPIRY,
            )
            for hold in holds:
                available = products[hold.product_id].available_to_sell()
                for variant in variants_by_product.get(hold.product_id, []):
                    if variant.pk == hold.variant_id:
                        available = min(available, variant.available_to_sell())
                if available < 0:
                    logger.error(
                        "COD order %s has no stock left for product %s variant "
                        "%s: short by %s (operator review)",
                        order.pk,
                        hold.product_id,
                        hold.variant_id,
                        min(-available, hold.quantity),
                    )
    return restored


def commit_order_sale(order, *, actor=None, session_key=None):
    """Convert holds, decrement stock and write the ledger.

    Idempotent on captured-payment state; must run in the caller's atomic block that
    writes it. Refuses having written nothing. ``actor`` is the movement's
    ``created_by`` (captures pass none); ``session_key`` also cleans that cart."""
    with transaction.atomic():
        # Re-locked rather than trusting the caller's instance: the guard reads
        # committed payment state, not a caller's uncommitted edits.
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.payment_status in CAPTURED_SALE_PAYMENT_STATUSES:
            logger.info(
                "Sale commit for order %s skipped: payment already %s; "
                "an earlier capture committed this sale",
                locked_order.id,
                locked_order.payment_status,
            )
            return

        consume_sold_lines(locked_order, session_key=session_key)

        # Re-read here, not taken from the caller, so the line set and the
        # decrement set are the same list by construction.
        order_items = list(locked_order.items.all())

        # Late-capture backstop: demand summed per variant, checked before any write.
        locked_products, resolved_variants = lock_available_products(
            order_items, exclude_order=locked_order
        )

        # Count the capture once, under the coupon lock, and refuse before writing.
        # Lock order is Order, products, coupon. The get() cannot miss: the FK is
        # SET_NULL, and deleting the coupon waits on the order row held here.
        if locked_order.coupon_id is not None:
            coupon = Coupon.objects.select_for_update().get(pk=locked_order.coupon_id)
            if not coupon_capture_eligible(coupon, locked_order):
                raise CouponUsageExceeded(
                    coupon.pk, coupon_committed_uses(coupon), coupon.usage_limit
                )
            coupon.used_count += 1
            coupon.save(update_fields=["used_count"])

        # ACTIVE only, so a retry is safe. A lapsed TTL does not block a paid order.
        locked_order.stock_reservations.filter(
            status=StockReservation.Status.ACTIVE
        ).update(status=StockReservation.Status.CONVERTED)

        # Legacy lines take the resolved variant: packers and the ledger read it.
        for item in order_items:
            resolved = resolved_variants.get((item.product_id, item.variant_id))
            if item.variant_id is None and resolved is not None:
                item.variant = resolved
                persist_fields = ["variant"]
                if not item.sku:
                    item.sku = resolved.sku
                    persist_fields.append("sku")
                item.save(update_fields=persist_fields)

        # One ledger row per (product, variant); variant-less lines use the product.
        sale_groups: dict[tuple[int, int | None], int] = {}
        for item in order_items:
            variant = resolved_variants[(item.product_id, item.variant_id)]
            key = (item.product_id, variant.pk if variant is not None else None)
            sale_groups[key] = sale_groups.get(key, 0) + item.quantity
        # Needed to re-arm back-in-stock opt-ins on a sellout (#241).
        aggregate_before = {
            product_id: product.sellable_stock()
            for product_id, product in locked_products.items()
        }
        for (product_id, variant_id), quantity in sale_groups.items():
            product = locked_products[product_id]
            variant = resolved_variants.get((product_id, variant_id))
            if variant is None:
                # Legacy (variant-less product) group: resolved key is the
                # (product, None) entry itself.
                product.stock -= quantity
                product.save(update_fields=["stock"])
                stock_after = product.stock
            else:
                variant.stock -= quantity
                variant.save(update_fields=["stock"])
                stock_after = variant.stock
            StockMovement.objects.create(
                product=product,
                variant=variant,
                order=locked_order,
                delta=-quantity,
                reason=StockMovement.Reason.SALE,
                stock_after=stock_after,
                note=f"Order #{locked_order.id}",
                created_by=actor,
            )
        for product_id, product in locked_products.items():
            if (
                aggregate_before.get(product_id, 0) > 0
                and product.sellable_stock() == 0
            ):
                Product._rearm_restock_notifications(product)

    emit(
        ORDER_SALE_COMMITTED,
        LifecycleEvent(
            ORDER_SALE_COMMITTED,
            locked_order.pk,
            locked_order.razorpay_payment_id or None,
            locked_order.razorpay_order_minor_units,
            "commit_order_sale",
        ),
    )


def bind_held_capture(order, *, gateway_payment_id, amount_minor, source):
    """Bind captured money to ``order`` as held for refund: sale refused, no stock or
    coupon consumed, still refundable.

    The sole writer of this shape for every held site (#66). ``held_for_refund_at``
    is stamped once and kept after settlement. Call inside the caller's atomic block
    with the order row locked; it mutates ``order`` so the recorded-refund
    reconcile sees the captured state. The caller records the refusal audit."""
    order.payment_status = PAYMENT_CAPTURED
    order.razorpay_payment_id = gateway_payment_id
    order.paid_at = order.paid_at or timezone.now()
    order.held_for_refund_at = order.held_for_refund_at or timezone.now()
    order.razorpay_order_minor_units = amount_minor
    order.save(
        update_fields=[
            "payment_status",
            "razorpay_payment_id",
            "paid_at",
            "held_for_refund_at",
            "razorpay_order_minor_units",
        ]
    )
    order.stock_reservations.filter(status=StockReservation.Status.ACTIVE).update(
        status=StockReservation.Status.RELEASED
    )
    logger.info(
        "Order %s capture held for refund via %s (payment %s); nothing sold",
        order.id,
        source,
        gateway_payment_id,
    )

    _reconcile_recorded_refunds(order, gateway_payment_id)
    # Register this emit before the _reconcile_after_commit hook below: on_commit
    # runs in order, so the refund intent survives a deadlocked reconcile.
    emit(
        PAYMENT_CAPTURE_HELD,
        LifecycleEvent(
            PAYMENT_CAPTURE_HELD, order.pk, gateway_payment_id, amount_minor, source
        ),
    )
    _reconcile_after_commit(gateway_payment_id)
