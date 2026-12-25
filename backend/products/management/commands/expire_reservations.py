"""Scheduled sweep marking lapsed ACTIVE stock reservations EXPIRED.

Sweeps the reservation book only: payment truth is untouched and a late
verify still proceeds on verify_payment's re-checked stock, so the cadence
must run well inside RESERVATION_TTL, which must exceed the
checkout-session window.
"""

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from orders.inventory import restore_cod_holds
from products.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
)


class Command(BaseCommand):
    help = (
        "Release expired checkout stock reservations (SPEC-12-03, §12.1 "
        "step 7): active holds with a lapsed expires_at are marked "
        "expired and each affected product lands a StockMovement ledger "
        "row. Idempotent: flips are conditional on status AND expiry, so "
        "holds released elsewhere or re-armed by a checkout retry are "
        "never double-released or resurrected."
    )

    def handle(self, *args, **options):
        # Returns None: call_command would print a non-None handle() result
        # as output text; the stdout summary is the operator-visible count.
        restored = restore_cod_holds()
        released = self._expire_stale(timezone.now())
        if options.get("verbosity", 1) >= 1:
            if restored:
                self.stdout.write(
                    f"expire_reservations: restored {restored} COD hold(s)."
                )
            self.stdout.write(
                f"expire_reservations: released {released} stale reservation(s)."
            )

    def _expire_stale(self, now):
        """Flip active+lapsed holds to EXPIRED and land the ledger rows.

        Status and expiry are re-checked by the conditional UPDATE, so a hold
        re-armed or released since the snapshot is skipped.
        """
        stale = list(
            StockReservation.objects.filter(
                status=StockReservation.Status.ACTIVE,
                expires_at__lte=now,
            ).values("id", "product_id", "variant_id", "order_id", "quantity")
        )
        if not stale:
            return 0

        by_sale_unit = {}
        for row in stale:
            key = (row["product_id"], row["variant_id"])
            by_sale_unit.setdefault(key, []).append(row)

        product_ids = {row["product_id"] for row in stale}
        named_ids = {variant_id for _, variant_id in by_sale_unit if variant_id}
        unnamed_product_ids = {
            product_id for product_id, variant_id in by_sale_unit if not variant_id
        }

        released = 0
        with transaction.atomic():
            # Every product, then every variant, ascending: the lock order.
            products = {
                product.pk: product
                for product in Product.objects.select_for_update(no_key=True)
                .filter(pk__in=product_ids)
                .order_by("id")
            }
            variants = {}
            active = {}
            for variant in (
                ProductVariant.objects.select_for_update(no_key=True)
                .filter(
                    Q(pk__in=named_ids) | Q(product_id__in=unnamed_product_ids),
                    product_id__in=product_ids,
                )
                .order_by("id")
            ):
                variants[(variant.product_id, variant.pk)] = variant
                if variant.is_active:
                    active.setdefault(variant.product_id, []).append(variant)

            for product_id, variant_id in sorted(
                by_sale_unit, key=lambda key: (key[0], key[1] or 0)
            ):
                rows = by_sale_unit[(product_id, variant_id)]
                variant = variants.get((product_id, variant_id))
                # A NULL hold belongs to the sole ACTIVE variant.
                if variant_id is None and len(active.get(product_id, [])) == 1:
                    variant = active[product_id][0]
                flipped = StockReservation.objects.filter(
                    pk__in=[row["id"] for row in rows],
                    status=StockReservation.Status.ACTIVE,
                    expires_at__lte=now,
                ).update(status=StockReservation.Status.EXPIRED)
                released += flipped
                if flipped:
                    self._record_release(products[product_id], variant, rows)
        return released

    @staticmethod
    def _record_release(product, variant, rows):
        """One ledger row per expired hold group, keyed by effective variant.

        A hold never left on-hand stock — it gated available-to-sell only —
        so the row records units returning to the pool, gated on the locked
        on-hand (the variant's, post-flip; the product column only for a
        variant-less legacy hold), with no actor because the sweep is a
        system action.
        """
        refs = ", ".join(f"#{row['order_id']}" for row in rows)
        units = sum(row["quantity"] for row in rows)
        StockMovement.objects.create(
            product=product,
            variant=variant,
            delta=0,
            reason=StockMovement.Reason.CORRECTION,
            stock_after=variant.stock if variant is not None else product.stock,
            note=(
                f"Expired checkout holds released (orders {refs}): "
                f"{units} unit(s) back to available-to-sell; on-hand "
                f"unchanged"
            )[:200],
            created_by=None,
        )
