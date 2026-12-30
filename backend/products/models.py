import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError, connection, models, transaction
from django.db.models.functions import Lower
from django.db.models.signals import post_save, pre_save
from django.utils import timezone
from django.utils.text import slugify

from common import notifications

logger = logging.getLogger("products.models")


NON_NEGATIVE_PRICE = MinValueValidator(0)


# The type half is ImageField's Pillow check; this ceiling is the size half,
# enforced before storage. Read at call time so settings overrides apply.
def _max_upload_bytes():
    return settings.MAX_UPLOAD_MB * 1024 * 1024


def validate_image_size(image):
    """Reject image files above MAX_UPLOAD_MB with a field-level error.

    Attached as a model-field validator so DRF and ModelForm both inherit one
    enforcement point; size is read via seek/tell because upload wrappers do
    not all expose .size.
    """
    # A stored file passed this when uploaded; reopening it would fail every
    # later save of a row whose file has gone missing.
    if not image or getattr(image, "_committed", False) or not image.file:
        return
    handle = image.file
    size = getattr(handle, "size", None)
    if size is None:
        position = handle.tell()
        size = handle.seek(0, os.SEEK_END)
        handle.seek(position)
    if size > _max_upload_bytes():
        raise ValidationError(
            f"Image exceeds the maximum upload size of {settings.MAX_UPLOAD_MB} MB."
        )


# Well below PostgreSQL's 65,535 bind-parameter limit.
_AGGREGATE_CHUNK = 500
# Single advisory-lock key for catalogue aggregate maintenance.
_CATALOGUE_LOCK_KEY = 354


def _aggregate_chunks(values, size=_AGGREGATE_CHUNK):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def lock_catalogue_aggregates():
    """Serialize variant aggregate maintenance, transaction-scoped.

    A re-parent's source product is only known after reading the variant, and
    locking the variant row first would invert the documented
    product -> variant order (a sale holds the product and waits for the
    variant). This advisory lock sits outside the row hierarchy: aggregate
    writers take it before any product row lock, so the source read and the
    product locks that follow see one stable state. Reentrant inside one
    transaction; no-op on engines without advisory locks (SQLite serializes
    writers).
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_CATALOGUE_LOCK_KEY])


def _send_bulk_save(signal, sender, instances, update_fields, **extra):
    for instance in instances:
        signal.send(
            sender=sender,
            instance=instance,
            raw=False,
            using=instance._state.db,
            update_fields=update_fields,
            **extra,
        )


class StockAdjustmentRefused(ValueError):
    """One item of a batch adjustment was refused; ``index`` names it."""

    def __init__(self, index, message):
        super().__init__(message)
        self.index = index


def _check_ledger_range(name, delta):
    delta_min, delta_max = connection.ops.integer_field_range(
        StockMovement._meta.get_field("delta").get_internal_type()
    )
    if not delta_min <= delta <= delta_max:
        raise ValueError(
            f"{name}: adjustment of {delta:+d} is outside the ledger "
            f"range ({delta_min}..{delta_max})."
        )


def _adjustment_target(name, variants, variant):
    if variant is not None:
        target = next((row for row in variants if row.pk == variant.pk), None)
        if target is None:
            raise ValueError(
                f"{name}: variant {variant.pk} does not belong to this product."
            )
        return target
    if len(variants) > 1:
        raise ValueError(
            f"{name}: adjustment requires an explicit variant; "
            f"the product has {len(variants)} variants."
        )
    return variants[0] if variants else None


def _adjusted_stock(model, label, stock, delta):
    new_stock = stock + delta
    if new_stock < 0:
        raise ValueError(
            f"{label}: adjustment of {delta:+d} would push stock below zero "
            f"(current: {stock})."
        )
    stock_max = connection.ops.integer_field_range(
        model._meta.get_field("stock").get_internal_type()
    )[1]
    if new_stock > stock_max:
        raise ValueError(
            f"{label}: adjustment of {delta:+d} would exceed the stock maximum "
            f"({stock_max})."
        )
    return new_stock


def _planned_level(index, product, variant, delta, variants):
    """``(target, resulting stock)`` of one batch item, or its refusal."""
    try:
        _check_ledger_range(product.name, delta)
        target = _adjustment_target(product.name, variants, variant)
        if target is None:
            return None, _adjusted_stock(
                type(product), product.name, product.stock, delta
            )
        label = f"{product.name} ({target.name})"
        return target, _adjusted_stock(type(target), label, target.stock, delta)
    except ValueError as error:
        raise StockAdjustmentRefused(index, str(error)) from None


def _stock_crossing(variants, target, stock, delta):
    """1 if the product came back into stock, -1 if it sold out, else 0.

    Judged on the aggregate sellable stock after the write (restock opt-ins are
    product-scoped): a stocked sibling means it never sold out, and an inactive
    target changes nothing sellable. ``stock`` is the written row's new value.
    """
    if variants:
        after = sum(row.stock for row in variants if row.is_active)
        before = after - delta if target.is_active else after
    else:
        # A variant-less row is not for sale, so it never comes back in stock.
        return -1 if stock == 0 < stock - delta else 0
    if after > 0 and before <= 0:
        return 1
    if after == 0 and before > 0:
        return -1
    return 0


class Product(models.Model):
    name = models.CharField(max_length=100)

    slug = models.SlugField(max_length=100, unique=True, null=True, blank=True)

    description = models.TextField()
    # Deprecated frozen columns kept for the order/checkout/inventory
    # fallback reads. New writes never move them; the stay null/0 defaults.
    price = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    size = models.PositiveBigIntegerField(default=0)
    # Parcel weight (grams); NULL defers to the shipping fallback chain
    # (variant override, then SHIPPING_DEFAULT_WEIGHT_GRAMS).
    weight_grams = models.PositiveIntegerField(null=True, blank=True)
    stock = models.PositiveBigIntegerField(default=0)
    # Back-in-stock episode counter: bumped on every 0->positive
    # sellable crossing; a relist mints no StockMovement to key on, so the
    # episode identity needs this stored column.
    restock_cycle = models.PositiveIntegerField(default=0)
    # Units withheld from available-to-sell; on-hand stock stays the ledger
    # authority, safety stock only narrows what may be promised.
    safety_stock = models.PositiveBigIntegerField(default=0)
    category = models.CharField(max_length=50)
    # Tax classification keys (rates live in tax.TaxRate); variant wins.
    tax_code = models.CharField(max_length=40, blank=True, default="", db_default="")
    hsn_code = models.CharField(max_length=12, blank=True, default="", db_default="")
    # Delist flips state only: never touch ``stock`` or write a StockMovement.
    # Default on-sale (a False default would empty the live catalogue).
    is_active = models.BooleanField(default=True)
    # Merchant delivery rule; False default keeps existing rows unchanged. Not
    # in the public payload: the storefront's same-named field is a shipping flag.
    free_shipping = models.BooleanField(default=False)
    image = models.ImageField(
        upload_to="products/",
        blank=True,
        null=True,
        validators=[validate_image_size],
    )
    # Variant-derived catalogue state. The list/search query used to
    # re-aggregate the whole variant table for every page and count; these
    # columns answer the same questions with a product-row read. Kept exact by
    # ProductVariant writes under the product row lock (product before variant).
    has_variants = models.BooleanField(default=False, editable=False)
    has_active_variants = models.BooleanField(default=False, editable=False)
    variant_min_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, editable=False
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # ``category`` is the public listing/filter key. ``slug`` and
        # ``ProductVariant.sku`` already have unique indexes; no status column.
        db_table = "products_products"
        indexes = [
            models.Index(fields=["category"], name="products_category_idx"),
            # The public catalogue's exact predicate, in page order. The
            # count is an index-only scan and the page walks the index until
            # LIMIT, instead of sorting every on-sale product.
            models.Index(
                fields=["-created_at", "-id"],
                name="products_catalogue_idx",
                condition=models.Q(is_active=True)
                & (models.Q(has_variants=False) | models.Q(has_active_variants=True)),
            ),
        ]

    _VARIANT_AGGREGATE_FIELDS = (
        "has_variants",
        "has_active_variants",
        "variant_min_price",
    )

    def refresh_variant_aggregates(self):
        """Recompute the variant-derived catalogue columns from the rows.

        Reads the variant table directly (never ``self.variants``): a
        prefetched related manager would answer from a stale cache. Callers
        that need the result to survive a concurrent variant write hold the
        product row lock first; the write path in ``ProductVariant.save``/
        ``delete`` does exactly that.
        """
        totals = ProductVariant.objects.filter(product_id=self.pk).aggregate(
            total=models.Count("id"),
            active=models.Count("id", filter=models.Q(is_active=True)),
            min_price=models.Min("price", filter=models.Q(is_active=True)),
        )
        self.has_variants = totals["total"] > 0
        self.has_active_variants = totals["active"] > 0
        # NULL means "no active variant has a price" (or no variants at all);
        # the catalogue's legacy fallback is applied when reading, never stored.
        self.variant_min_price = totals["min_price"]
        Product.objects.filter(pk=self.pk).update(
            **{field: getattr(self, field) for field in self._VARIANT_AGGREGATE_FIELDS}
        )
        return self

    @classmethod
    def refresh_aggregate_rows(cls, product_ids, using=None):
        """Recompute the aggregates for many products in bulk.

        One UPDATE per chunk, so a variant bulk write does not turn into one
        aggregate query per product. Callers hold the product row locks.
        """
        ids = sorted(set(product_ids))
        if not ids:
            return
        variant_rows = ProductVariant.objects.using(using).filter(
            product=models.OuterRef("pk")
        )
        active_rows = variant_rows.filter(is_active=True)
        min_price = (
            active_rows.values("product")
            .annotate(value=models.Min("price"))
            .values("value")
        )
        for chunk in _aggregate_chunks(ids):
            cls.objects.using(using).filter(pk__in=chunk).update(
                has_variants=models.Exists(variant_rows),
                has_active_variants=models.Exists(active_rows),
                variant_min_price=models.Subquery(min_price),
            )

    @classmethod
    def bulk_save_prices(cls, products, legacy):
        """``save()`` for many rows whose only movable column is a variant-less
        row's price. ``legacy`` is that subset; signals still fire once per row.

        Takes no lock: the caller holds, in one transaction, the aggregate
        advisory lock and the product rows.
        """
        if legacy and ProductVariant.objects.filter(product__in=legacy).exists():
            raise ValueError("products.price is frozen once variants exist")
        slugged = [product for product in products if product.slug]
        _send_bulk_save(pre_save, cls, slugged, None)
        cls.objects.bulk_update([row for row in legacy if row.slug], ["price"])
        _send_bulk_save(post_save, cls, slugged, None, created=False)
        for product in products:
            if not product.slug:
                # Slug generation retries per row on the unique constraint.
                product.save()

    def _slug_candidates(self):
        """Yield slug candidates for a row that arrived without one.

        The DB unique constraint is the concurrency authority — ``save()``
        retries on IntegrityError rather than checking first; split from
        ``save()`` because PostgreSQL enforces the column bound and SQLite
        does not, so an over-long name fails on only one engine.
        """
        # Read the bound off the model's own field: hard-coded literals rot
        # the moment the column changes.
        max_length = self._meta.get_field("slug").max_length
        base_slug = slugify(self.name) or "product"
        yield base_slug[:max_length]
        suffix = 2
        while True:
            # Truncate the base, not the finished candidate: the suffix would be
            # cut off, collisions would repeat, and the walk would never end.
            marker = f"-{suffix}"
            yield f"{base_slug[: max_length - len(marker)]}{marker}"
            suffix += 1

    # #108/#130 slice E — the flip: once variant rows exist they are the
    # price/stock authority, so the legacy columns are frozen. Creation
    # (no persisted row yet) still writes the opening balance; a product
    # with no variant rows keeps the pre-variant legacy behaviour.
    _LEGACY_FROZEN_FIELDS = ("price", "stock")

    def _guard_legacy_frozen(self, update_fields, persisted=None):
        """Reject a direct legacy price/stock mutation on a variant product.

        Post-flip a ``save()`` (full or ``update_fields``) that moves
        ``price``/``stock`` away from the persisted row is refused: the
        variant rows carry the live values and every stock mutation must
        land a variant-keyed StockMovement. Releasing this guard is the
        code-only rollback path before soak completes. Queryset
        ``update()`` bypasses ``save()`` by design (Django semantics);
        writers in this codebase go through save/adjust_stock.

        Variant existence is read with a fresh FK query, never
        ``self.variants``: a prefetched related manager answers
        ``exists()`` from its (possibly stale) ``_prefetched_objects_cache``
        (#187 F5). When called from ``save()`` the persisted row passed in
        is the ``select_for_update()`` re-read taken in the same
        transaction as the write.
        """
        if self.pk is None:
            return
        fields = (
            set(update_fields)
            if update_fields is not None
            else set(self._LEGACY_FROZEN_FIELDS)
        )
        if not fields.intersection(self._LEGACY_FROZEN_FIELDS):
            return
        if persisted is None:
            persisted = (
                Product.objects.filter(pk=self.pk).values("price", "stock").first()
            )
        if persisted is None:
            return
        if not ProductVariant.objects.filter(product_id=self.pk).exists():
            return
        for field in self._LEGACY_FROZEN_FIELDS:
            persisted_value = (
                persisted[field]
                if isinstance(persisted, dict)
                else getattr(persisted, field)
            )
            if field in fields and getattr(self, field) != persisted_value:
                raise ValueError(
                    f"products.{field} is frozen once variants exist "
                    f"(#108/#130 variant authority); write the variant row "
                    f"instead (field: {field})"
                )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # Materialize once: the guard and the write both consume it.
            update_fields = list(update_fields)
            kwargs["update_fields"] = update_fields
        aggregates_at_stake = update_fields is not None and bool(
            set(update_fields).intersection(self._VARIANT_AGGREGATE_FIELDS)
        )
        frozen_at_stake = self.pk is not None and (
            update_fields is None
            or bool(set(update_fields).intersection(self._LEGACY_FROZEN_FIELDS))
            or aggregates_at_stake
        )
        if not frozen_at_stake:
            # Creation, or a partial save that cannot move a frozen column:
            # no guard, no lock (the pre-#187 fast path).
            self._save_with_generated_slug(*args, **kwargs)
            return
        # Guard and write run in one transaction under the product row
        # lock — adjust_stock's order (product first; this path locks no
        # variant rows) — so a variant committed mid-save is seen by the
        # guard instead of raced past it. The comparison runs BEFORE the
        # Preservation copy below: a full save of a stale instance
        # must not roll the episode counter or the legacy stock column
        # back (both move only via ledger writers — adjust_stock, F()
        # updates — never via a catalogue save; forms expose neither on
        # update), but on a variant product a disagreeing stale stock is
        # refused rather than silently overwritten.
        with transaction.atomic():
            persisted = (
                Product.objects.select_for_update(no_key=True)
                .filter(pk=self.pk)
                .first()
            )
            self._guard_legacy_frozen(update_fields, persisted=persisted)
            if persisted is not None:
                if update_fields is None:
                    self.restock_cycle = persisted.restock_cycle
                    self.stock = persisted.stock
                if update_fields is None or aggregates_at_stake:
                    # A stale instance must never overwrite aggregates a
                    # variant write committed after it was loaded.
                    for name in self._VARIANT_AGGREGATE_FIELDS:
                        setattr(self, name, getattr(persisted, name))
            self._save_with_generated_slug(*args, **kwargs)

    def adopt_image_into_gallery(self):
        """Give an ``image`` the gallery does not hold its primary row, before
        the admin writes the gallery back to ``image``. A gallery of pooled
        variant photos alone does not hold it."""
        if not self.image:
            return
        rows = ProductImage.objects.filter(product=self)
        if rows.filter(
            models.Q(is_primary=True) | models.Q(image=self.image.name)
        ).exists():
            return
        ProductImage.objects.create(
            product=self, image=self.image.name, is_primary=True
        )

    def mirror_image_into_gallery(self, replaced=""):
        """After a direct ``image`` write, the primary gallery row follows it;
        clearing ``image`` drops the row that held ``replaced``."""
        if not self.image:
            if replaced:
                ProductImage.objects.filter(product=self, image=replaced).delete()
            return
        primary = ProductImage.objects.filter(product=self, is_primary=True).first()
        if primary is None:
            primary = ProductImage(product=self)
        primary.image = self.image.name
        primary.is_primary = True
        primary.save()

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            lock_products_for_delete([self.pk])
            return super().delete(*args, **kwargs)

    def _save_with_generated_slug(self, *args, **kwargs):
        if self.slug:
            super().save(*args, **kwargs)
            return

        for candidate in self._slug_candidates():
            self.slug = candidate
            try:
                # Each attempt gets its own savepoint so a rejected insert
                # leaves the outer transaction usable for the retry.
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                # Only the slug constraint is retryable (both engines name it in
                # the error); anything else is a real defect and must propagate.
                if "slug" not in str(exc):
                    raise
                continue

        raise AssertionError("slug candidate walk exhausted")  # pragma: no cover

    def sellable_stock(self):
        """On-hand sellable units: active variants summed, or the legacy
        column for a product with no variant rows (pre-variant shape)."""
        variants = list(self.variants.all())
        if not variants:
            return self.stock
        return sum(variant.stock for variant in variants if variant.is_active)

    def adjust_stock(
        self, user, delta: int, reason: str, note: str = "", *, variant=None, order=None
    ) -> "StockMovement":
        """Admin-side manual inventory adjustment; raises ValueError below zero.

        Every stock mutation lands a StockMovement row — no silent inventory
        edits. Post-flip (#108/#130) the movement is variant-keyed: an
        explicit ``variant`` wins, else the product's sole variant row is
        resolved; a multi-variant product without one is refused (no
        unambiguous target), and a product with no variant rows keeps the
        legacy column path.
        """
        _check_ledger_range(self.name, delta)
        with transaction.atomic():
            # Locked re-reads: the instance snapshot is stale once payment
            # decrements under a lock, so guard and ledger see real values.
            # Lock order product -> variants id ASC matches the sale writer;
            # FOR NO KEY UPDATE admits concurrent FK KEY SHARE commits.
            locked = Product.objects.select_for_update(no_key=True).get(pk=self.pk)
            variants = list(
                locked.variants.select_for_update(no_key=True).order_by("id")
            )
            target = _adjustment_target(locked.name, variants, variant)

            if target is not None:
                new_stock = _adjusted_stock(
                    ProductVariant,
                    f"{locked.name} ({target.name})",
                    target.stock,
                    delta,
                )
                target.stock = new_stock
                target.save(update_fields=["stock"])
                movement: StockMovement = StockMovement.objects.create(
                    product=locked,
                    variant=target,
                    order=order,
                    delta=delta,
                    reason=reason,
                    note=note,
                    stock_after=target.stock,
                    created_by=user
                    if getattr(user, "is_authenticated", False)
                    else None,
                )
                current_stock = target.stock
            else:
                new_stock = _adjusted_stock(Product, locked.name, locked.stock, delta)
                locked.stock = new_stock
                locked.save(update_fields=["stock"])
                self.stock = locked.stock
                movement = StockMovement.objects.create(
                    product=locked,
                    order=order,
                    delta=delta,
                    reason=reason,
                    note=note,
                    stock_after=locked.stock,
                    created_by=user
                    if getattr(user, "is_authenticated", False)
                    else None,
                )
                current_stock = locked.stock
            crossing = _stock_crossing(variants, target, current_stock, delta)
            # The episode counter bump and the durable enqueue land in this
            # transaction (DB rows only, no SMTP under the lock verify_payment
            # shares); rollback drops both.
            if crossing > 0:
                locked.restock_cycle += 1
                locked.save(update_fields=["restock_cycle"])
                self._enqueue_back_in_stock_notifications(locked)
            elif crossing < 0:
                self._rearm_restock_notifications(locked)
            return movement

    @staticmethod
    def preview_bulk_adjust(items, variants_by_product):
        """What :meth:`bulk_adjust_stock` would do, under the same refusals."""
        levels = []
        for index, (product, variant, delta, _reason, _note) in enumerate(items):
            variants = variants_by_product.get(product.pk, [])
            target, resulting = _planned_level(index, product, variant, delta, variants)
            levels.append(
                {
                    "product_id": product.pk,
                    "variant_id": target.pk if target is not None else None,
                    "delta": delta,
                    "current_stock": (target or product).stock,
                    "resulting_stock": resulting,
                }
            )
        return levels

    @classmethod
    def bulk_adjust_stock(cls, user, items, variants_by_product):
        """``adjust_stock`` for many rows, validated in memory and written set-wise.

        ``items`` are ``(product, variant or None, delta, reason, note)``, one per
        target row. Signals still fire once per written row. All or nothing:
        ``StockAdjustmentRefused`` is raised before the first write.

        Takes no lock: the caller holds, in one transaction, the aggregate
        advisory lock, the product rows and every variant of them.
        """
        actor = user if getattr(user, "is_authenticated", False) else None
        movements, variant_rows, legacy, inactive_ids = [], [], [], set()
        restocked, sold_out = [], []
        for index, (product, variant, delta, reason, note) in enumerate(items):
            variants = variants_by_product.get(product.pk, [])
            target, resulting = _planned_level(index, product, variant, delta, variants)
            if target is None:
                row = product
                legacy.append(product)
            else:
                row = target
                variant_rows.append(target)
                if not target.is_active:
                    inactive_ids.add(product.pk)
            row.stock = resulting
            movements.append(
                StockMovement(
                    product=product,
                    variant=target,
                    delta=delta,
                    reason=reason,
                    note=note,
                    stock_after=row.stock,
                    created_by=actor,
                )
            )
            crossing = _stock_crossing(variants, target, row.stock, delta)
            if crossing > 0:
                product.restock_cycle += 1
                restocked.append(product)
            elif crossing < 0:
                sold_out.append(product)

        fields = frozenset({"stock"})
        _send_bulk_save(pre_save, ProductVariant, variant_rows, fields)
        ProductVariant.objects.bulk_update(variant_rows, ["stock"])
        _send_bulk_save(post_save, ProductVariant, variant_rows, fields, created=False)
        cls.refresh_aggregate_rows(inactive_ids)
        cls._bulk_save_column(legacy, "stock")
        _send_bulk_save(pre_save, StockMovement, movements, None)
        StockMovement.objects.bulk_create(movements)
        _send_bulk_save(post_save, StockMovement, movements, None, created=True)
        cls._bulk_save_column(restocked, "restock_cycle")
        # Before the claims, so an opt-in re-armed by this batch can be claimed.
        cls._rearm_restock_notifications(*sold_out)
        cls._bulk_enqueue_back_in_stock(restocked)
        return movements

    @classmethod
    def _bulk_save_column(cls, products, field):
        """``save(update_fields=[field])`` for many product rows."""
        slugged = [product for product in products if product.slug]
        fields = frozenset({field})
        _send_bulk_save(pre_save, cls, slugged, fields)
        cls.objects.bulk_update(slugged, [field])
        _send_bulk_save(post_save, cls, slugged, fields, created=False)
        for product in products:
            if not product.slug:
                # Slug generation retries per row on the unique constraint.
                product.save(update_fields=[field])

    @staticmethod
    def _rearm_restock_notifications(*products):
        """Sell-out re-arm (positive -> 0): clear the spent stamp so the next
        restock re-mails opted-in customers — one email per stock cycle.
        """
        if not products:
            return
        RestockNotification.objects.filter(
            product__in=products, active=True, notified_at__isnull=False
        ).update(notified_at=None)

    @classmethod
    def register_back_in_stock_release(cls, product):
        """Relist half of the deferred back-in-stock notification.

        A restock landing while delisted is suppressed rather than silently
        dropped: nothing is claimed, and the relist registers the same fan-out
        (keyed on the cycle that restock already bumped) so waiting opt-ins
        are released once the product is buyable.
        """
        cls._enqueue_back_in_stock_notifications(product)

    @classmethod
    def _enqueue_back_in_stock_notifications(cls, product):
        """Claim every armed opt-in and enqueue its mail durably (#241).

        Runs inside the caller's transaction: the conditional claim
        (``notified_at`` stamp) and the ``enqueue_durable`` intent+outbox
        rows commit or roll back together, and no SMTP round trip happens
        here — the drain loop delivers, retries, or dead-letters. An
        inactive product claims nothing so the relist can deliver later.
        """
        if not Product.objects.filter(pk=product.pk, is_active=True).exists():
            return
        cycle = (
            Product.objects.filter(pk=product.pk)
            .values_list("restock_cycle", flat=True)
            .first()
        )
        if cycle is None:
            return

        armed = RestockNotification.objects.filter(
            product=product,
            active=True,
            notified_at__isnull=True,
        ).select_related("user")
        for preference in armed:
            cls._claim_and_enqueue(preference, cycle)

    @classmethod
    def _bulk_enqueue_back_in_stock(cls, products):
        """The batch form: ``products`` are locked rows already in memory."""
        cycles = {row.pk: row.restock_cycle for row in products if row.is_active}
        if not cycles:
            return
        armed = RestockNotification.objects.filter(
            product_id__in=cycles,
            active=True,
            notified_at__isnull=True,
        ).select_related("user")
        for preference in armed:
            cls._claim_and_enqueue(preference, cycles[preference.product_id])

    @staticmethod
    def _claim_and_enqueue(preference, cycle):
        # Re-check the whole arming predicate at claim time: an opt-out
        # or a competing cycle that landed first must not be enqueued.
        claimed = RestockNotification.objects.filter(
            pk=preference.pk, active=True, notified_at__isnull=True
        ).update(notified_at=timezone.now())
        if not claimed:
            return
        intent = notifications.enqueue_durable(
            BACK_IN_STOCK_EVENT,
            {"preference": preference, "restock_cycle": cycle},
            occurrence=f"restock:{preference.product_id}:{cycle}:{preference.pk}",
        )
        if intent is None:
            # task: PR250-delta1 — a failed notification write must
            # never roll back stock truth; release the claim to re-arm.
            RestockNotification.objects.filter(pk=preference.pk).update(
                notified_at=None
            )
            logger.error(
                "back-in-stock intent could not be persisted product=%s preference=%s",
                preference.product_id,
                preference.pk,
            )

    @property
    def stock_health(self) -> str:
        stock = self.sellable_stock()
        if stock == 0:
            return "out"
        if stock <= 5:
            return "low"
        return "ok"

    def available_to_sell(self, *, at=None, exclude_order=None):
        """The canonical aggregate ATS: on-hand minus safety stock and holds.

        Post-flip on-hand is the active-variant sum (legacy column only for
        a variant-less product). ``safety_stock`` stays product-level: it is
        subtracted once from the aggregate, never per variant (#108/#130
        slice E assumption, flagged in the PR). A hold counts only while
        ACTIVE and unexpired; the expiry sweep owns terminal status, so a
        lapsed hold stops narrowing ATS immediately. ``exclude_order`` is
        the capture-time view: the order's own holds are already its
        reservation, not competition for the units.
        """
        now = at if at is not None else timezone.now()
        holds = self.stock_reservations.filter(
            status=StockReservation.Status.ACTIVE,
            expires_at__gt=now,
        )
        # A retired variant's stock is outside the active sum, so its hold
        # must not narrow it too; NULL holds stay aggregate-attributed.
        holds = holds.filter(
            models.Q(variant__isnull=True) | models.Q(variant__is_active=True)
        )
        if exclude_order is not None:
            holds = holds.exclude(order=exclude_order)
        reserved = holds.aggregate(total=models.Sum("quantity"))["total"] or 0
        return self.sellable_stock() - self.safety_stock - reserved

    def __str__(self):
        return self.name


class ProductImage(models.Model):
    MAX_PER_PRODUCT = 10

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="images",
    )
    image = models.ImageField(
        upload_to="products/gallery/",
        validators=[validate_image_size],
    )
    alt_text = models.CharField(max_length=160, blank=True, default="")
    position = models.PositiveSmallIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("position", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["product"],
                condition=models.Q(is_primary=True),
                name="products_one_primary_image_per_product",
            ),
        ]

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.is_primary and self.product_id is not None:
                siblings = ProductImage.objects.filter(product_id=self.product_id)
                if self.pk is not None:
                    siblings = siblings.exclude(pk=self.pk)
                siblings.update(is_primary=False)
            super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.product_id}: image {self.pk}"


def lock_variants_for_delete(variant_ids):
    """Lock doomed variants FOR UPDATE, ascending, after their product.

    A child row committed between the delete's collection and its DELETE would
    fail the foreign key; FOR UPDATE makes that commit wait.
    """
    for chunk in _aggregate_chunks(sorted(variant_ids)):
        list(
            ProductVariant.objects.select_for_update()
            .filter(pk__in=chunk)
            .order_by("id")
        )


def lock_products_for_delete(product_ids):
    """Lock doomed products, then their variants, before a cascading delete."""
    ids = sorted(product_ids)
    for chunk in _aggregate_chunks(ids):
        list(Product.objects.select_for_update().filter(pk__in=chunk).order_by("id"))
    lock_variants_for_delete(
        ProductVariant.objects.filter(product_id__in=ids).values_list("pk", flat=True)
    )


class ProductVariantQuerySet(models.QuerySet):
    """Bulk writes keep Product's variant aggregates exact or are refused.

    ``update()``/``bulk_update()`` cannot maintain them, so the columns they
    derive from are refused; ``bulk_create()`` and ``delete()`` refresh the
    affected products under the product row locks (product before variant).
    """

    def _lock_products(self, product_ids):
        ids = sorted(set(product_ids))
        for chunk in _aggregate_chunks(ids):
            list(
                Product.objects.select_for_update(no_key=True)
                .filter(pk__in=chunk)
                .order_by("id")
            )
        return ids

    def update(self, **kwargs):
        derived = {"product", "product_id", "price", "is_active"}.intersection(kwargs)
        if derived:
            raise ValueError(
                "ProductVariant product/price/is_active updates must go "
                "through save(): the Product catalogue aggregates are "
                f"maintained there (fields: {', '.join(sorted(derived))})."
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        derived = {"product", "product_id", "price", "is_active"}.intersection(fields)
        if derived:
            raise ValueError(
                "ProductVariant product/price/is_active bulk updates must go "
                "through save(): the Product catalogue aggregates are "
                f"maintained there (fields: {', '.join(sorted(derived))})."
            )
        return super().bulk_update(objs, fields, *args, **kwargs)

    def bulk_reprice(self, variants):
        """Price-only ``save()`` for many variants, signals once per row.

        A price write moves no stock, so no sell-out can need a restock re-arm.
        """
        variants = list(variants)
        if not variants:
            return
        fields = frozenset({"price"})
        with transaction.atomic(savepoint=False):
            lock_catalogue_aggregates()
            ids = self._lock_products(row.product_id for row in variants)
            _send_bulk_save(pre_save, self.model, variants, fields)
            # A plain queryset: this class refuses ``price`` in bulk_update
            # because that path alone would not refresh the aggregates.
            models.QuerySet(self.model).bulk_update(variants, ["price"])
            Product.refresh_aggregate_rows(ids)
            _send_bulk_save(post_save, self.model, variants, fields, created=False)

    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        product_ids = {obj.product_id for obj in objs if obj.product_id is not None}
        with transaction.atomic():
            lock_catalogue_aggregates()
            ids = self._lock_products(product_ids)
            created = super().bulk_create(objs, *args, **kwargs)
            Product.refresh_aggregate_rows(ids)
        return created

    def delete(self):
        with transaction.atomic():
            # A re-parent moves a row between reading its product and locking
            # that product; the advisory lock is the aggregate-writer order
            # (see lock_catalogue_aggregates), so the ids read under it are
            # stable and every product that owned a deleted row is refreshed.
            lock_catalogue_aggregates()
            product_ids = set(self.values_list("product_id", flat=True))
            ids = self._lock_products(product_ids)
            lock_variants_for_delete(self.values_list("pk", flat=True))
            result = super().delete()
            Product.refresh_aggregate_rows(ids)
        return result


class ProductVariant(models.Model):
    """A sellable variant of a product.

    ``price`` NULL means no variant price is exposed. Post-flip (#108/#130
    slice E) ``stock`` is the order-time authority: sales decrement the
    bought variant and ledger a variant-keyed movement. A blank SKU is
    generated on save; the unique constraint is still the concurrency
    authority.
    """

    objects = ProductVariantQuerySet.as_manager()

    # task: T-20261120-003
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="variants",
    )
    name = models.CharField(max_length=100)
    # Variant photo points into the product's ProductImage pool. The legacy
    # ImageField column is preserved frozen/deprecated for migration reverse.
    image = models.ForeignKey(
        "ProductImage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="variants",
    )
    # Keeps the old column name so pre-cutover code still reads and writes it.
    legacy_image = models.ImageField(
        db_column="image",
        upload_to="products/variants/",
        blank=True,
        null=True,
        validators=[validate_image_size],
    )
    sku = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    stock = models.PositiveBigIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Per-variant tax classification; blank falls back to the product's.
    tax_code = models.CharField(max_length=40, blank=True, default="", db_default="")
    hsn_code = models.CharField(max_length=12, blank=True, default="", db_default="")
    position = models.PositiveSmallIntegerField(default=0, blank=True)
    # Structured mirror of the display name; optional because a variant may
    # be labelled with only a free-form name.
    size_value = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
    )
    size_unit = models.CharField(max_length=8, blank=True)
    # Per-variant parcel-weight override (grams); NULL falls back to the
    # product's weight, then the shipping default setting.
    weight_grams = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                models.F("product"),
                Lower("name"),
                name="uniq_product_variant_name_ci",
            ),
        ]
        indexes = [
            models.Index(
                fields=["product", "is_active"],
                name="variant_product_active_idx",
            ),
        ]

    def _sku_candidates(self):
        """Yield SKU candidates for a row that arrived without one.

        Mirrors ``Product.save``: the DB unique constraint is the concurrency
        authority, so the save retries on IntegrityError instead of probing
        first. Candidates stay inside the column bound so PostgreSQL accepts
        what SQLite already did.
        """
        max_length = self._meta.get_field("sku").max_length
        product_slug = self.product.slug or f"product-{self.product_id}"
        name_slug = slugify(self.name) or "variant"
        base = f"{product_slug}-{name_slug}"
        yield base[:max_length]
        suffix = 2
        while True:
            marker = f"-{suffix}"
            yield f"{base[: max_length - len(marker)]}{marker}"
            suffix += 1

    def _active_stock_total(self):
        return (
            ProductVariant.objects.filter(
                product_id=self.product_id, is_active=True
            ).aggregate(total=models.Sum("stock"))["total"]
            or 0
        )

    def _refresh_product_aggregates(self):
        # The parent instance is kept in sync too: callers inside this
        # transaction may read it right after the write.
        self.product.refresh_variant_aggregates()

    def _validate_image_ownership(self, update_fields):
        if (
            self.pk is not None
            and update_fields is not None
            and not {"image", "image_id", "product", "product_id"}.intersection(
                update_fields
            )
        ):
            return
        if self.image_id is None:
            return
        owner_id = (
            ProductImage.objects.filter(pk=self.image_id)
            .values_list("product_id", flat=True)
            .first()
        )
        if owner_id is None:
            raise ValidationError("Variant image does not exist.")
        if self.product_id is not None and owner_id != self.product_id:
            raise ValidationError("Variant image must belong to the variant's product.")

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        self._validate_image_ownership(list(update_fields) if update_fields else None)
        # Retiring the last stocked variant is a product-wide sellout:
        # re-arm back-in-stock opt-ins like every other sellout path, or a
        # claimed row strands the next episode. The parent
        # product row is locked first (adjust_stock's lock order) so two
        # concurrent retirements serialize: the second reads its aggregate
        # after the first commits. Queryset update() bypasses this, as
        # everywhere else in Django.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # Writing the FK attname directly bypasses the descriptor that
            # would repoint the cached parent; drop the stale cache so the
            # refresh below targets the product the row is actually on.
            for field in self._meta.concrete_fields:
                if (
                    field.is_relation
                    and field.attname in update_fields
                    and field.name not in update_fields
                ):
                    self._state.fields_cache.pop(field.name, None)
        if self.pk is None:
            if self.product_id is None:
                # No parent to lock: let Django raise the FK error as before.
                self._save_with_generated_sku(*args, **kwargs)
                return
            # Creation flips the product to variant authority: the product
            # lock serializes Product.save()'s freeze guard and the
            # aggregate refresh against it.
            with transaction.atomic():
                Product.objects.select_for_update(no_key=True).filter(
                    pk=self.product_id
                ).first()
                self._save_with_generated_sku(*args, **kwargs)
                self._refresh_product_aggregates()
            return

        derived_at_stake = self._derived_state_at_stake(kwargs)
        if not derived_at_stake and self.is_active:
            # Stock-only save (the sale decrement): no aggregate can move.
            self._save_with_generated_sku(*args, **kwargs)
            return

        with transaction.atomic():
            if derived_at_stake:
                # Before any product row lock: see lock_catalogue_aggregates.
                lock_catalogue_aggregates()
            persisted = (
                ProductVariant.objects.filter(pk=self.pk)
                .values("is_active", "product_id")
                .first()
            )
            source_id = persisted["product_id"] if persisted else None
            lock_ids = {self.product_id}
            if source_id is not None:
                lock_ids.add(source_id)
            list(
                Product.objects.select_for_update(no_key=True)
                .filter(pk__in=lock_ids)
                .order_by("id")
            )
            aggregate_before = (
                self._active_stock_total()
                if persisted and persisted["is_active"]
                else None
            )
            self._save_with_generated_sku(*args, **kwargs)
            if aggregate_before and self._active_stock_total() == 0:
                Product._rearm_restock_notifications(self.product)
            self._refresh_product_aggregates()
            if source_id is not None and source_id != self.product_id:
                # Re-parenting moved a row between products: the source lost
                # it, so both sides are refreshed (both rows are locked above).
                Product.refresh_aggregate_rows([source_id])

    def _derived_state_at_stake(self, kwargs):
        """Whether this save can move the Product catalogue aggregates.

        A targeted stock-only save (the sale decrement) cannot, so it must
        not take the product lock the money path's lock-shape pins count.
        A full save may move anything, so it is treated as at stake.
        """
        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            return True
        derived = {"price", "is_active"}
        # A relation is written under either its name or its attname
        # (``product`` / ``product_id``); both move the aggregate's input.
        for field in self._meta.concrete_fields:
            if field.is_relation:
                derived.update({field.name, field.attname})
        return bool(derived.intersection(update_fields))

    def _save_with_generated_sku(self, *args, **kwargs):
        # task: T-20261120-003
        if self.sku:
            super().save(*args, **kwargs)
            return

        for candidate in self._sku_candidates():
            self.sku = candidate
            try:
                # Same savepoint pattern as Product.save: a rejected insert
                # must leave the outer transaction usable for the retry.
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                # Only the SKU constraint is retryable; other constraints (the
                # case-insensitive name key) are real input defects.
                if "sku" not in str(exc):
                    raise
                continue

        raise AssertionError("sku candidate walk exhausted")  # pragma: no cover

    def delete(self, *args, **kwargs):
        # Queryset deletes bypass this re-arm; the admin bulk delete repeats it.
        if self.pk is None:
            return super().delete(*args, **kwargs)
        with transaction.atomic():
            # self.product_id may be stale after a re-parent; the row read
            # under the aggregate-writer lock is the authority.
            lock_catalogue_aggregates()
            product_id = (
                ProductVariant.objects.filter(pk=self.pk)
                .values_list("product_id", flat=True)
                .first()
            )
            if product_id is None:
                return super().delete(*args, **kwargs)
            product = (
                Product.objects.select_for_update(no_key=True)
                .filter(pk=product_id)
                .first()
            )
            lock_variants_for_delete([self.pk])
            aggregate_before = (
                ProductVariant.objects.filter(
                    product_id=product_id, is_active=True
                ).aggregate(total=models.Sum("stock"))["total"]
                or 0
            )
            result = super().delete(*args, **kwargs)
            aggregate_after = (
                ProductVariant.objects.filter(
                    product_id=product_id, is_active=True
                ).aggregate(total=models.Sum("stock"))["total"]
                or 0
            )
            if aggregate_before and aggregate_after == 0:
                Product._rearm_restock_notifications(product)
            product.refresh_variant_aggregates()
            return result

    def available_to_sell(self, *, at=None, exclude_order=None):
        """Per-variant ATS: this variant's stock minus its live holds.

        ``safety_stock`` is deliberately not subtracted here — it stays a
        product-level aggregate (see ``Product.available_to_sell``).
        Pre-flip legacy holds (``variant`` NULL) are attributed to the sole
        ACTIVE variant, since they reserved its units before holds were
        variant-keyed; with no or several active variants a legacy hold
        belongs to no variant and only narrows the aggregate.
        """
        now = at if at is not None else timezone.now()
        live = StockReservation.objects.filter(
            status=StockReservation.Status.ACTIVE,
            expires_at__gt=now,
        )
        # Keys on the active count, the same rule the sale's lock check uses;
        # a retired row never inherits a NULL hold.
        if self.is_active and self.product.variants.filter(is_active=True).count() == 1:
            holds = live.filter(
                models.Q(variant=self)
                | models.Q(variant__isnull=True, product=self.product)
            )
        else:
            holds = live.filter(variant=self)
        if exclude_order is not None:
            holds = holds.exclude(order=exclude_order)
        reserved = holds.aggregate(total=models.Sum("quantity"))["total"] or 0
        return self.stock - reserved

    def __str__(self):
        return f"{self.product.name} - {self.name} ({self.sku})"


# loaddata writes through Model.save_base(raw=True), bypassing save(), so the
# aggregate maintainer would never run for fixture rows. These two signal
# receivers are the public hook on that path: pre_save remembers the row's
# persisted product (a fixture may move the FK) and locks every affected
# Product before the row is written; post_save refreshes the aggregates under
# that same lock.
_RAW_SOURCE_PRODUCT_ID = "_raw_source_product_id"


def _remember_raw_variant_source(sender, instance, raw, using, **kwargs):
    if not raw:
        return
    product_ids = {instance.product_id}
    if instance.pk is not None:
        source_id = (
            sender.objects.using(using)
            .filter(pk=instance.pk)
            .values_list("product_id", flat=True)
            .first()
        )
        if source_id is not None:
            product_ids.add(source_id)
            setattr(instance, _RAW_SOURCE_PRODUCT_ID, source_id)
    product_ids.discard(None)
    if not product_ids:
        return
    # Products before the variant row write, or loaddata inverts the lock order
    # and deadlocks against a concurrent ProductVariant.save().
    with transaction.atomic(using=using):
        list(
            Product.objects.using(using)
            .select_for_update(no_key=True)
            .filter(pk__in=product_ids)
            .order_by("id")
        )


def _refresh_raw_variant_aggregates(sender, instance, raw, using, **kwargs):
    if not raw:
        return
    product_ids = {instance.product_id}
    source_id = getattr(instance, _RAW_SOURCE_PRODUCT_ID, None)
    if source_id is not None:
        product_ids.add(source_id)
        delattr(instance, _RAW_SOURCE_PRODUCT_ID)
    with transaction.atomic(using=using):
        list(
            Product.objects.using(using)
            .select_for_update(no_key=True)
            .filter(pk__in=product_ids)
            .order_by("id")
        )
        Product.refresh_aggregate_rows(product_ids, using=using)


pre_save.connect(
    _remember_raw_variant_source,
    sender=ProductVariant,
    dispatch_uid="products.raw_variant_source",
)
post_save.connect(
    _refresh_raw_variant_aggregates,
    sender=ProductVariant,
    dispatch_uid="products.raw_variant_aggregate",
)


class StockMovement(models.Model):
    """Audit ledger for every inventory mutation: a stock change without a
    movement row is a bug.
    """

    class Reason(models.TextChoices):
        SALE = "sale", "Sale"
        RESTOCK = "restock", "Restock"
        CORRECTION = "correction", "Stock correction"
        DAMAGE = "damage", "Damaged / write-off"
        RETURNED = "returned", "Customer return"
        OTHER = "other", "Other"

    # PROTECT: the ledger is the audit trail for every stock change,
    # so a product with movements cannot be hard-deleted out from under it —
    # delist (is_active=False) removes it from sale without erasing history.
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="stock_movements",
    )
    # task: T-20261120-003 — additive during the variant train: the ledger is
    # variant-keyed once writers move, and PROTECT keeps a sale's ledger row
    # from losing its variant.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.PROTECT,
        related_name="stock_movements",
        null=True,
        blank=True,
    )
    # Relational sale evidence: the sale writer stamps the order
    # it sold for; SET_NULL keeps the ledger if an order row is ever removed.
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stock_movements",
    )
    delta = models.IntegerField()
    stock_after = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=20, choices=Reason.choices)
    note = models.CharField(max_length=200, blank=True, default="")
    created_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stock_movements",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        verbose_name = "Stock movement"
        verbose_name_plural = "Stock movements"

    def __str__(self):
        return f"{self.product.name}: {self.delta:+d} ({self.reason})"


BACK_IN_STOCK_EVENT = "product.back_in_stock"


class RestockNotification(models.Model):
    """A customer's opt-in to one back-in-stock email for one product.

    One row per owner shape (account x-or guest address, enforced by a DB
    check constraint); the unique constraints are the race authority, and a
    spent ``notified_at`` stamp keeps one email per stock cycle until a
    sell-out re-arms the row.
    """

    # NULL means a GUEST opt-in whose owner is ``email``; CASCADE drops an
    # account's opt-ins, while guest rows die with the product.
    user = models.ForeignKey(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="restock_notifications",
        null=True,
        blank=True,
    )
    # Guest address, stored normalized (strip + lower). Account rows keep ""
    # and never NULL — the XOR constraint reads the empty/non-empty split.
    email = models.EmailField(max_length=254, blank=True, default="")
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="restock_notifications",
    )
    # task: T-20261120-003 — nullable until the variant-keyed writers land;
    # CASCADE because an opt-in carries no financial record.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.CASCADE,
        related_name="restock_notifications",
        null=True,
        blank=True,
    )
    active = models.BooleanField(default=True)
    notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "product"],
                name="uniq_user_product_restock_optin",
            ),
            # Guests need their own key: SQL NULLs are distinct, so (user,
            # product) never collides — get_or_create relies on this constraint.
            models.UniqueConstraint(
                fields=["email", "product"],
                condition=models.Q(user__isnull=True),
                name="uniq_guest_email_product_restock_optin",
            ),
            # An opt-in has exactly one owner: account (user set) xor guest
            # (email set).
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, email="")
                    | models.Q(user__isnull=True, email__gt="")
                ),
                name="restock_owner_xor_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["product", "active", "notified_at"],
                name="restock_trigger_idx",
            ),
        ]
        verbose_name = "Restock notification"
        verbose_name_plural = "Restock notifications"

    def __str__(self):
        state = "active" if self.active else "opted out"
        owner = self.user_id if self.user_id is not None else self.email
        return f"{owner} -> {self.product_id} ({state})"


class StockReservation(models.Model):
    """A time-limited hold on units of a product for an in-flight checkout.

    Reserved inventory is the sum of active holds' ``quantity`` and
    available-to-sell is derived, never stored; the schema carries only the
    state the checkout/reconciliation writers transition.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        CONVERTED = "converted", "Converted"
        RELEASED = "released", "Released"
        EXPIRED = "expired", "Expired"

    # COD cash lands days later: its hold ends with the order, never by TTL.
    ORDER_LIFETIME_EXPIRY = datetime(9999, 1, 1, tzinfo=UTC)

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="stock_reservations",
    )
    # task: T-20261120-003 — nullable during the additive train; a hold dies
    # with the variant it reserved.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.CASCADE,
        related_name="stock_reservations",
        null=True,
        blank=True,
    )
    # String FK to avoid a circular import: orders.models already imports
    # products.models, so products must not import orders at load.
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.CASCADE,
        related_name="stock_reservations",
    )
    # Nullable because guest checkouts have no account; NULL means the hold
    # belongs to a guest. The order FK beside it is always present.
    owner = models.ForeignKey(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="stock_reservations",
        null=True,
        blank=True,
    )
    quantity = models.PositiveBigIntegerField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # One hold per (order, product, bought variant); NULL-variant holds
        # key on (order, product) alone, since NULLs never collide.
        constraints = [
            models.UniqueConstraint(
                fields=["order", "product"],
                condition=models.Q(variant__isnull=True),
                name="uniq_order_product_reservation_legacy",
            ),
            models.UniqueConstraint(
                fields=["order", "product", "variant"],
                condition=models.Q(variant__isnull=False),
                name="uniq_order_product_reservation_variant",
            ),
        ]
        # Serves the reconciler's sweep (status=active AND expires_at<=now).
        indexes = [
            models.Index(
                fields=["status", "expires_at"],
                name="stockres_status_expires_idx",
            ),
        ]
        verbose_name = "Stock reservation"
        verbose_name_plural = "Stock reservations"

    @classmethod
    def expiry_from_now(cls):
        """``expires_at`` for a reservation minted now: now + RESERVATION_TTL.

        Read at call time so env/test overrides apply — a module-level constant
        would freeze the first-seen value.
        """
        return timezone.now() + timedelta(seconds=settings.RESERVATION_TTL)

    def __str__(self):
        return f"{self.product.name}: {self.quantity} reserved ({self.status})"
