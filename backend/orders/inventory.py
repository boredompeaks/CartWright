"""The one place an order's sale is committed to inventory, shared by the
customer callback and the signed webhook so the two capture paths cannot
disagree about what committing a sale means.

It re-locks the order and products (ascending pk, for deadlock avoidance), is
idempotent on the order's captured-payment state, raises StockUnavailable or
CouponUsageExceeded having written nothing, and takes only the purchased units
out of the cart, after commit."""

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
    """A product's demand cannot be covered by canonical available-to-sell.

    Carries the product, requested and available counts (0 when the product row
    is gone) and is raised before any mutation, so the caller's transaction is
    untouched.
    """

    def __init__(self, product_id, requested, available):
        self.product_id = product_id
        self.requested = requested
        self.available = available
        super().__init__(
            f"product {product_id}: {requested} requested, {available} available"
        )


class CouponUsageExceeded(Exception):
    """One more capture would exceed the coupon's usage limit.

    Carries the coupon, the captures already recorded and the limit. Raised
    before any mutation, so the caller's transaction is untouched and the
    counter can never pass the limit.
    """

    def __init__(self, coupon_id, used_count, usage_limit):
        self.coupon_id = coupon_id
        self.used_count = used_count
        self.usage_limit = usage_limit
        super().__init__(
            f"coupon {coupon_id}: {used_count} of {usage_limit} uses captured"
        )


def coupon_hold_cutoff():
    """Oldest creation that still counts as a live *prepaid* coupon hold.

    wt38 (#236): the TTL bounds prepaid holds only. A COD order's cash
    lands at the door, days after checkout, so its hold is tied to the
    order lifecycle instead (see :func:`_live_coupon_holds`).
    """
    return timezone.now() - timedelta(seconds=settings.RESERVATION_TTL)


def _pending_coupon_holds(coupon):
    """Orders that can still consume ``coupon``: not cancelled, not captured.

    COD shapes: ``cod_pending`` can still collect. ``cod_collected`` is
    already in ``used_count`` and ``cod_refused`` released its slot, so
    neither is a hold. A cancelled COD order retains ``cod_pending`` by
    design, which is why the cancelled exclusion must come first.
    """
    return (
        Order.objects.filter(coupon_id=coupon.pk)
        .exclude(status="cancelled")
        .exclude(payment_status__in=CAPTURED_SALE_PAYMENT_STATUSES)
        .exclude(payment_status__in=COD_SETTLED_PAYMENT_STATUSES)
    )


def _live_coupon_holds(coupon):
    """Holds that currently consume a slot of ``coupon``.

    A COD ``cod_pending`` order holds at any age -- until it collects
    (committed in ``used_count``), is cancelled, or is refused, the TTL
    cannot free its slot for a second admission. Every other pending
    order (prepaid) holds only inside the reservation window, exactly
    as before wt38.
    """
    return _pending_coupon_holds(coupon).filter(
        Q(payment_status="cod_pending") | Q(created_at__gte=coupon_hold_cutoff())
    )


def coupon_committed_uses(coupon):
    """Effective committed uses of ``coupon``.

    ``used_count`` plus COD redemptions that collected at the limit and
    were recorded capped instead (wt38-delta1, #236). Without the capped
    rows a later limit increase would hand their slots to fresh discounts
    a second time. An unsaved coupon has no capped rows.
    """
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
    """How many pending holds rank ahead of ``order`` for a capture slot.

    Live holds (a durable COD hold at any age, or any hold inside the
    reservation window) rank ahead of lapsed ones, and within live holds
    the earlier order wins (a deterministic winner if legacy/direct rows
    ever over-subscribe the limit). A lapsed prepaid order has no
    reservation left to defend, so other lapsed orders do not count
    against it: once the live holds are gone, the first lapsed order to
    capture takes the slot. A COD order is always live while pending,
    so it ranks by creation order against every other live hold.
    """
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
    """True when ``order`` may take one of the coupon's remaining captures.

    The single definition shared by the customer-callback pre-check and the
    sale writer. Captured orders are already in ``used_count``; pending holds
    ahead of this order consume the rest of the limit.
    """
    if coupon.usage_limit is None:
        return True
    return (
        coupon_committed_uses(coupon) + coupon_holds_ahead(coupon, order)
        < coupon.usage_limit
    )


def coupon_capture_eligible(coupon, order, *, now=None):
    """True when ``coupon`` can be captured for ``order`` right now.

    Combines the coupon's own validity window with the capture-slot rule, so
    payment initiation and the capture writers refuse the same coupons.
    """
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
    """Lock demanded product rows, then their variant rows, both id-ascending.

    The canonical order is documented in ``docs/conventions.md`` ("Lock
    order"): product rows before shipping rows. Checkout calls this before it
    prices delivery, so a checkout never waits for a shipping row while
    holding a product the way a capture (which locks products first) can.
    NO KEY UPDATE rather than FOR UPDATE: writers still serialize against
    each other and against products' FOR UPDATE writers, while the deferred
    FK checks at COMMIT take KEY SHARE on these rows and would wait out
    their lock_timeout behind a plain FOR UPDATE. Returns
    ``(products_by_id, variants_by_product_id)``.
    """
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
    """Lock demanded products then variants (both id-ascending) and enforce
    canonical per-variant ATS plus the product-level safety aggregate.

    Returns ``(locked_products, resolved_variants)``: products keyed by id,
    and the variant each ``(product_id, variant_id)`` demand key resolves
    to (a legacy ``variant_id=None`` line resolves to the product's sole
    variant row, or stays ``None`` for a variant-less product). Raises
    ``StockUnavailable`` before the caller mints or converts anything.

    Enforcement per product: every demanded variant's quantity must fit
    that variant's own stock net of its live holds (legacy NULL-variant
    holds attribute to the sole variant), AND the total demanded must fit
    the product aggregate (sum of active variant stocks net of holds)
    minus ``safety_stock`` — safety stays product-level (#108/#130 slice E
    assumption: Σ variant ATS ≥ safety_stock), subtracted once, never per
    variant. A variant-less product keeps the exact legacy figure
    (``stock - safety_stock - holds``).
    """
    required = required_quantities(lines)
    product_ids = {product_id for product_id, _variant_id in required}
    # All variant rows of demanded products are locked in id order after the
    # products: the aggregate check reads every active variant, and the
    # shared hierarchy (product -> variant) keeps writers deadlock-free.
    locked_products, variants_by_product = lock_product_rows(lines)

    now = timezone.now()
    holds_qs = StockReservation.objects.filter(
        product_id__in=product_ids,
        status=StockReservation.Status.ACTIVE,
        expires_at__gt=now,
    )
    if exclude_order is not None:
        holds_qs = holds_qs.exclude(order=exclude_order)
    live_holds: dict[tuple[int, int | None], int] = {}
    for product_id, variant_id, quantity in holds_qs.values_list(
        "product_id", "variant_id", "quantity"
    ):
        key = (product_id, variant_id)
        live_holds[key] = live_holds.get(key, 0) + quantity

    # Resolve every demand key to a variant row (or the legacy column),
    # merging keys that land on the same variant.
    demanded: dict[tuple[int, int | None], int] = {}
    resolved_variants = {}
    for (product_id, variant_id), wanted in required.items():
        product = locked_products.get(product_id)
        if product is None:
            raise StockUnavailable(product_id, wanted, 0)
        rows = variants_by_product.get(product_id, [])
        if variant_id is not None:
            variant = next((row for row in rows if row.pk == variant_id), None)
            if variant is None:
                raise StockUnavailable(product_id, wanted, 0)
            target_key = (product_id, variant.pk)
        elif len(rows) == 0:
            variant = None
            target_key = (product_id, None)
        elif len([row for row in rows if row.is_active]) == 1:
            # Legacy line on a product with one live variant (the #121
            # backfill shape): resolves to that variant.
            variant = next(row for row in rows if row.is_active)
            target_key = (product_id, variant.pk)
        else:
            # Pre-flip legacy line on a multi-variant product (only
            # reachable at capture for orders minted before the flip;
            # new checkouts refuse ambiguous lines in the scan): the
            # customer bought the product, not a variant, so allocate
            # deterministically to the first active variant (id order)
            # whose own stock covers the line on its own. No single
            # covering variant -> refused with the best available figure.
            covering = next(
                (
                    row
                    for row in rows
                    if row.is_active
                    and row.stock - live_holds.get((product_id, row.pk), 0) >= wanted
                ),
                None,
            )
            if covering is None:
                best = max(
                    (
                        row.stock - live_holds.get((product_id, row.pk), 0)
                        for row in rows
                        if row.is_active
                    ),
                    default=0,
                )
                raise StockUnavailable(product_id, wanted, best)
            variant = covering
            target_key = (product_id, variant.pk)
        resolved_variants[(product_id, variant_id)] = variant
        resolved_variants[target_key] = variant
        demanded[target_key] = demanded.get(target_key, 0) + wanted

    def variant_raw(variant):
        # task: PR174-delta1
        # A NULL hold belongs to the sole ACTIVE variant, never to a retired
        # row: attributing it to both double-counts it in the aggregate.
        holds = live_holds.get((variant.product_id, variant.pk), 0)
        rows = variants_by_product.get(variant.product_id, [])
        if variant.is_active and len([row for row in rows if row.is_active]) == 1:
            holds += live_holds.get((variant.product_id, None), 0)
        return variant.stock - holds

    demanded_by_product: dict[int, int] = {}
    for (product_id, _variant_id), wanted in demanded.items():
        demanded_by_product[product_id] = (
            demanded_by_product.get(product_id, 0) + wanted
        )

    aggregate_checked = set()
    for (product_id, variant_id), wanted in sorted(
        demanded.items(), key=lambda item: (item[0][0], item[0][1] or 0)
    ):
        product = locked_products[product_id]
        rows = variants_by_product.get(product_id, [])
        if variant_id is None:
            available = (
                product.stock
                - live_holds.get((product_id, None), 0)
                - product.safety_stock
            )
            if wanted > available:
                raise StockUnavailable(product_id, wanted, available)
            continue
        variant = next(row for row in rows if row.pk == variant_id)
        raw = variant_raw(variant)
        if wanted > raw:
            raise StockUnavailable(product_id, wanted, raw)
        # Aggregate safety gate, once per product (checked on its first
        # demanded variant in the sorted walk).
        if product_id in aggregate_checked:
            continue
        aggregate_checked.add(product_id)
        aggregate_raw = sum(
            variant_raw(row) for row in rows if row.is_active or row.pk == variant_id
        )
        if len([row for row in rows if row.is_active]) != 1:
            aggregate_raw -= live_holds.get((product_id, None), 0)
        aggregate_available = aggregate_raw - product.safety_stock
        total_wanted = demanded_by_product[product_id]
        if total_wanted > aggregate_available:
            raise StockUnavailable(product_id, total_wanted, aggregate_available)

    return locked_products, resolved_variants


def restore_cod_holds():
    """Re-arm lapsed holds of COD orders that are still open.

    An order placed under the prepaid TTL may have been resold since: its hold
    comes back anyway, so nothing more sells, and the shortfall is logged.
    """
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
    """Commit ``order``'s sale: convert holds, decrement stock, ledger the rows.

    Idempotent on the order's captured-payment state and must run inside the
    caller's atomic block that writes that state; raises StockUnavailable having
    written nothing. ``actor`` is the ``StockMovement.created_by`` (payment
    captures are system mutations and pass none). ``session_key`` names the
    paying browser's cart, cleaned along with the order's linked one.
    """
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

        # Sufficiency re-check before the first mutation, with demand SUMMED per
        # (product, variant): a per-line check would wave two lines of 2 through
        # against a stock of 3 and then drive the unsigned column negative on
        # PostgreSQL. The caller's reservation gate is the primary authority;
        # this is the late-capture backstop, so it reads ATS net of other
        # live holds.
        locked_products, resolved_variants = lock_available_products(
            order_items, exclude_order=locked_order
        )

        # Coupon usage is the capture record: increment once per captured order
        # under this row lock, and never past the limit. The checkout hold is
        # the admission gate; this is the backstop for captures that bypass it
        # (the signed webhook) or whose hold aged out while the order sat
        # pending. Live holds rank ahead of lapsed ones, so an expired order
        # cannot take a slot that a later checkout was admitted for. Checked
        # before the increment, so a refusal writes nothing. Taken after the
        # product locks to keep the shared Order -> products -> coupon order
        # both capture writers use. Eligibility is the one initiation truth
        # (active + window + slot) evaluated here on this locked fresh row,
        # so a coupon expiring between initiation and capture is refused.
        #
        # This get() cannot miss: Order.coupon is SET_NULL, so deleting the
        # coupon blocks on the Order row this transaction already holds locked.
        if locked_order.coupon_id is not None:
            coupon = Coupon.objects.select_for_update().get(pk=locked_order.coupon_id)
            if not coupon_capture_eligible(coupon, locked_order):
                raise CouponUsageExceeded(
                    coupon.pk, coupon_committed_uses(coupon), coupon.usage_limit
                )
            coupon.used_count += 1
            coupon.save(update_fields=["used_count"])

        # Filtering on ACTIVE makes the conversion retry-safe; a lapsed TTL is
        # deliberately not a gate (expiry belongs to the sweep), so a paid
        # order's holds are not swept away.
        locked_order.stock_reservations.filter(
            status=StockReservation.Status.ACTIVE
        ).update(status=StockReservation.Status.CONVERTED)

        # Persist the resolved variant onto legacy lines (pre-flip orders
        # whose line named no variant): packers read sku/variant from the
        # line, and the ledger's variant must be the line's variant.
        for item in order_items:
            resolved = resolved_variants.get((item.product_id, item.variant_id))
            if item.variant_id is None and resolved is not None:
                item.variant = resolved
                persist_fields = ["variant"]
                if not item.sku:
                    item.sku = resolved.sku
                    persist_fields.append("sku")
                item.save(update_fields=persist_fields)

        # Decrement the bought variant (resolved exactly as the lock step
        # resolved it), one ledger row per (product, variant) group with
        # ``stock_after`` the variant's post-sale on-hand. A variant-less
        # legacy line stays on the product column, movement unkeyed.
        sale_groups: dict[tuple[int, int | None], int] = {}
        for item in order_items:
            variant = resolved_variants[(item.product_id, item.variant_id)]
            key = (item.product_id, variant.pk if variant is not None else None)
            sale_groups[key] = sale_groups.get(key, 0) + item.quantity
        # Pre-sale aggregates: a product-wide positive->zero crossing here
        # must re-arm back-in-stock opt-ins exactly like the adjust_stock
        # sellout does, or a spent row strands every later episode (#241).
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
    """Bind already-captured gateway money to ``order`` as held for refund.

    The money is real and captured, but the sale was refused (stock or coupon
    slot), so no stock moves, no coupon is consumed and fulfilment stays
    pending — the order is pending with a captured payment, refundable
    through the existing seam. This is the sole writer of that shape for
    every held site (verify x3, webhook x2, #66 slice); it stamps
    ``held_for_refund_at`` once, retained after settlement as "was held"
    evidence — the caller's settlement audit detail is display only.

    Must run inside the caller's atomic block with the order row already
    locked, and mutates the caller's instance so the recorded-refund
    reconciliation below sees the captured state. The caller records the
    reason-specific refusal audit (stock conflict / coupon invalid) carrying
    ``settlement="held_for_refund"`` beside this bind; ``source`` names the
    refusing surface for the log line. Refunds recorded before the payment
    was bound are reconciled here, inside the same transaction, via the
    reconciler in the recorded-refunds leaf this module imports at top.
    """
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
    # task: PR299-deadlock-fix -- on_commit callbacks run in registration
    # order, so the held emit (the durable refund intent) is registered
    # before the best-effort reconcile: a deadlocked reconcile callback must
    # never leave captured money with no intent.
    emit(
        PAYMENT_CAPTURE_HELD,
        LifecycleEvent(
            PAYMENT_CAPTURE_HELD, order.pk, gateway_payment_id, amount_minor, source
        ),
    )
    _reconcile_after_commit(gateway_payment_id)
