from django.db.models import F
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from common.money import quantize_money
from common.permissions import user_has_capability
from config.openapi import enum_ref_field

from .models import (
    NON_NEGATIVE_PRICE,
    Product,
    ProductImage,
    ProductVariant,
    StockMovement,
    lock_catalogue_aggregates,
    lock_variants_for_delete,
)


# task: T-20261120-009 — products may not import orders.serializers.MoneyField
# (the layer map allows no products -> orders edge), so a derived money value
# leaves through the same 2-dp representation that field publishes.
def _money_string(value):
    return f"{quantize_money(value):f}"


BULK_ITEMS_LIMIT = 100


class BulkPriceItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(min_value=1)
    price = serializers.DecimalField(
        max_digits=10, decimal_places=2, validators=[NON_NEGATIVE_PRICE]
    )


class BulkPriceRequestSerializer(serializers.Serializer):
    items = BulkPriceItemSerializer(
        many=True, allow_empty=False, max_length=BULK_ITEMS_LIMIT
    )


class BulkPriceUpdatedSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    price = serializers.CharField(allow_null=True)


class BulkPriceResponseSerializer(serializers.Serializer):
    updated = BulkPriceUpdatedSerializer(many=True)


class BulkStockItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(min_value=1)
    variant_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    delta = serializers.IntegerField()
    reason = enum_ref_field("ReasonEnum")
    note = serializers.CharField(required=False, allow_blank=True, max_length=200)


class BulkStockRequestSerializer(serializers.Serializer):
    items = BulkStockItemSerializer(
        many=True, allow_empty=False, max_length=BULK_ITEMS_LIMIT
    )


class BulkStockAdjustedSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    variant_id = serializers.IntegerField(allow_null=True)
    movement_id = serializers.IntegerField()
    delta = serializers.IntegerField()
    stock_after = serializers.IntegerField()
    reason = enum_ref_field("ReasonEnum")
    note = serializers.CharField()


class BulkStockResponseSerializer(serializers.Serializer):
    adjusted = BulkStockAdjustedSerializer(many=True)


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ["id", "image", "alt_text", "position", "is_primary"]
        read_only_fields = fields


class _ProductVariantSerializer(serializers.ModelSerializer):
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        allow_null=True,
        validators=[NON_NEGATIVE_PRICE],
    )

    class Meta:
        model = ProductVariant
        fields = [
            "id",
            "name",
            "image",
            "sku",
            "price",
            "stock",
            "is_active",
            "position",
            "size_value",
            "size_unit",
        ]
        # A blank SKU is generated on save and a NULL price means "no variant
        # price", exactly as the model's own contract reads.
        extra_kwargs = {
            "sku": {"required": False, "allow_blank": True},
        }


class ProductSerializer(serializers.ModelSerializer):
    """Public product surface: an explicit whitelist instead of ``__all__``, so
    future model columns are never auto-exposed; the field set is pinned by a
    test.

    ``price`` and ``stock`` are variant-derived while variant rows exist. A
    legacy product with no variant rows falls back to its own columns, so the
    migration that added variant authority cannot erase it from the store.
    """

    # task: T-20261120-009
    price = serializers.SerializerMethodField()
    stock = serializers.SerializerMethodField()
    in_stock = serializers.SerializerMethodField()
    variant_count = serializers.SerializerMethodField()
    variants = serializers.SerializerMethodField()
    gallery = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            "id",
            "name",
            "slug",
            "description",
            "price",
            "size",
            "stock",
            "category",
            "image",
            "created_at",
            "in_stock",
            "variant_count",
            "variants",
            "gallery",
        ]

    def _has_variant_rows(self, obj):
        # task: T-20261206-001 — zero variant rows is the pre-V8 legacy shape;
        # rows that exist but are all inactive stay unsellable, not legacy.
        return bool(obj.variants.all())

    def _active_variants(self, obj):
        return [variant for variant in obj.variants.all() if variant.is_active]

    def _visible_variants(self, obj):
        variants = list(obj.variants.all())
        if self.context.get("staff"):
            return variants
        return [variant for variant in variants if variant.is_active]

    @extend_schema_field({"type": "string", "nullable": True})
    def get_price(self, obj):
        if not self._has_variant_rows(obj):
            return _money_string(obj.price)
        prices = [variant.price for variant in self._active_variants(obj)]
        prices = [price for price in prices if price is not None]
        return _money_string(min(prices)) if prices else None

    @extend_schema_field(OpenApiTypes.INT)
    def get_stock(self, obj):
        if not self._has_variant_rows(obj):
            return obj.stock
        return sum(variant.stock for variant in self._active_variants(obj))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_in_stock(self, obj):
        return self.get_stock(obj) > 0

    @extend_schema_field(OpenApiTypes.INT)
    def get_variant_count(self, obj):
        return len(self._visible_variants(obj))

    @extend_schema_field(_ProductVariantSerializer(many=True))
    def get_variants(self, obj):
        return _ProductVariantSerializer(self._visible_variants(obj), many=True).data

    @extend_schema_field(ProductImageSerializer(many=True))
    def get_gallery(self, obj):
        return ProductImageSerializer(obj.images.all(), many=True).data


class _ProductWriteSerializer(serializers.ModelSerializer):
    """Staff write surface: the same product fields plus nested ``variants``.

    A create or update that names ``variants`` replaces the set and must name
    at least one; a create that omits the key keeps the legacy client working
    by minting one default variant from the submitted price/stock.
    """

    # task: T-20261120-009
    price = serializers.DecimalField(
        max_digits=10, decimal_places=2, validators=[NON_NEGATIVE_PRICE]
    )
    variants = _ProductVariantSerializer(many=True, required=False, allow_empty=False)

    class Meta:
        model = Product
        fields = [
            "id",
            "name",
            "slug",
            "description",
            "price",
            "size",
            "stock",
            "category",
            "image",
            "created_at",
            "variants",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Post-flip (#108/#130) the legacy stock column is frozen on
        # existing rows: a REST write of it would bypass the ledger, so
        # updates expose it read-only (stock changes ride ``variants`` or
        # the adjust endpoint). ``price`` stays writable but is routed to
        # the sole variant in ``update`` — the frozen column never moves.
        # Creation's opening balance stays writable for both.
        if self.instance is not None:
            self.fields["stock"].read_only = True

    def validate_variants(self, variants):
        names = set()
        for variant in variants:
            # A partial PATCH still replaces the set, so every row must carry
            # the one required column; a missing key here would 500 on the
            # dictionary access below. task: T-20261120-009
            name = variant.get("name")
            if not name:
                raise serializers.ValidationError(
                    "Every variant row must include a name."
                )
            key = name.strip().lower()
            if key in names:
                raise serializers.ValidationError(
                    "Variant names must be unique within a product."
                )
            names.add(key)
        return variants

    @staticmethod
    def _requested_active_stock(variants, existing_by_name=None):
        # An omitted ``stock`` on a name-matched existing variant means
        # "unchanged" (a price-only edit), never zero: counting it as
        # zero would ledger a phantom sellout in _replace_variants.
        existing_by_name = existing_by_name or {}

        def effective(payload):
            if "stock" in payload:
                return payload["stock"]
            matched = existing_by_name.get(payload.get("name", "").strip().lower())
            return matched.stock if matched is not None else 0

        def effective_active(payload):
            # An omitted ``is_active`` on a name-matched existing variant
            # means "unchanged" too: the reconcile only assigns submitted
            # fields, so a retained retired row stays retired. Defaulting
            # it to active would count its stock as sellable here while
            # the row never actually contributes.
            if "is_active" in payload:
                return payload["is_active"]
            matched = existing_by_name.get(payload.get("name", "").strip().lower())
            return matched.is_active if matched is not None else True

        return sum(
            effective(variant) for variant in variants if effective_active(variant)
        )

    def _price_has_one_destination(self):
        """The sole active variant, or the legacy column of a variant-less row."""
        locked = self.context.get("locked_variants")
        if locked is None:
            return (
                self.instance.variants.filter(is_active=True).count() == 1
                or not self.instance.variants.exists()
            )
        rows = locked.get(self.instance.pk, [])
        return not rows or sum(row.is_active for row in rows) == 1

    def validate(self, attrs):
        # task: T-20261206-001 — aggregate variant stock is the sellable
        # quantity, so changing it is an inventory adjustment, not a
        # catalogue-metadata edit. Post-flip the gate is PER VARIANT: a
        # redistribution between variants at constant total still moves
        # checkout sellable stock, so any active per-name stock change
        # (add/remove/retire included) requires inventory.adjust.
        variants = attrs.get("variants")
        # Refused before any write: with no single destination the price would
        # be dropped behind a 200. Submitted ``variants`` carry their own.
        if (
            self.instance is not None
            and variants is None
            and "price" in attrs
            and not self._price_has_one_destination()
        ):
            raise serializers.ValidationError(
                {
                    "price": (
                        "Price can only be set directly when the product "
                        "has exactly one active variant; set variant "
                        "prices instead."
                    )
                }
            )
        if self.instance is not None and variants is not None:
            existing = {
                variant.name.strip().lower(): variant
                for variant in self.instance.variants.all()
            }
            current = {
                name: variant.stock
                for name, variant in existing.items()
                if variant.is_active
            }

            def effective_stock(payload):
                if "stock" in payload:
                    return payload["stock"]
                matched = existing.get(payload.get("name", "").strip().lower())
                return matched.stock if matched is not None else 0

            def effective_active(payload):
                # Same resolution as _requested_active_stock: an omitted
                # flag on a retained row preserves its current activation.
                if "is_active" in payload:
                    return payload["is_active"]
                matched = existing.get(payload.get("name", "").strip().lower())
                return matched.is_active if matched is not None else True

            requested = {
                variant.get("name", "").strip().lower(): effective_stock(variant)
                for variant in variants
                if effective_active(variant)
            }
            if requested != current:
                request = self.context.get("request")
                user = getattr(request, "user", None)
                if not user_has_capability(user, "inventory.adjust"):
                    raise PermissionDenied(
                        "You do not have permission to perform this action."
                    )
        return attrs

    def create(self, validated_data):
        variants = validated_data.pop("variants", None)
        product = super().create(validated_data)
        product.mirror_image_into_gallery()
        if variants is None:
            ProductVariant.objects.create(
                product=product,
                name="Default",
                price=product.price,
                stock=product.stock,
            )
        else:
            self._replace_variants(product, variants, opening=True)
        return product

    def update(self, instance, validated_data):
        variants = validated_data.pop("variants", None)
        if variants is not None or "price" in validated_data:
            # Before the product row lock taken by Product.save(): the nested
            # variant writes below re-enter this same transaction-scoped lock.
            lock_catalogue_aggregates()
        # Post-flip the legacy price column is frozen (the model guard
        # refuses moving it on a variant product), so a submitted price
        # is routed to the sole variant row instead of the column. A
        # variant-less product keeps the legacy column write, and a
        # submitted ``variants`` set (its own prices) wins over both.
        price = validated_data.pop("price", None)
        has_variants = instance.variants.exists()
        if price is not None and not has_variants:
            validated_data["price"] = price
        replaced = instance.image.name
        instance = super().update(instance, validated_data)
        if "image" in validated_data:
            instance.mirror_image_into_gallery(replaced)
        if variants is not None:
            self._replace_variants(instance, variants)
        elif has_variants and price is not None:
            # Sole ACTIVE variant (retired rows may still exist and must
            # not block the price write).
            active = instance.variants.filter(is_active=True)
            if active.count() == 1:
                sole = active.get()
                sole.price = price
                sole.save(update_fields=["price"])
        return instance

    def _mint_movement(self, product, *, variant, delta, stock_after):
        request = self.context.get("request")
        actor = getattr(request, "user", None)
        StockMovement.objects.create(
            product=product,
            variant=variant,
            delta=delta,
            reason=StockMovement.Reason.CORRECTION,
            note="catalogue variant replacement",
            stock_after=stock_after,
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
        )

    @staticmethod
    def _active_contribution(stock, is_active):
        return stock if is_active else 0

    def _redistribution_plan(self, variants, existing, by_name):
        """Per-variant active-contribution deltas for a constant-total edit.

        Returns ``(ready, pending_new)``: ready rows are existing variants
        (retained or dropped) whose contribution moved, mintable now;
        ``pending_new`` maps a payload index to ``(delta, stock_after)``
        for a variant the reconcile loop is about to create. A dropped
        variant's ready movement references its row, so the reconcile
        retires it instead of deleting it under the ledger.
        """
        ready = []
        pending_new = {}
        claimed_ids = set()
        for index, payload in enumerate(variants):
            key = (payload.get("name") or "").strip().lower()
            target = by_name.get(key)
            if target is not None and target.id not in claimed_ids:
                claimed_ids.add(target.id)
                new_stock = payload.get("stock", target.stock)
                new_active = payload.get("is_active", target.is_active)
                new_contrib = self._active_contribution(new_stock, new_active)
                old_contrib = self._active_contribution(target.stock, target.is_active)
                if new_contrib != old_contrib:
                    ready.append((target, new_contrib - old_contrib, new_contrib))
            else:
                new_contrib = self._active_contribution(
                    payload.get("stock", 0), payload.get("is_active", True)
                )
                if new_contrib:
                    pending_new[index] = (new_contrib, new_contrib)
        for old in existing:
            if old.id in claimed_ids:
                continue
            old_contrib = self._active_contribution(old.stock, old.is_active)
            if old_contrib:
                ready.append((old, -old_contrib, 0))
        return ready, pending_new

    @staticmethod
    def _is_referenced(variant):
        return (
            variant.cart_items.exists()
            or variant.order_items.exists()
            or variant.stock_movements.exists()
            or variant.stock_reservations.exists()
        )

    def _replace_variants(self, product, variants, *, opening=False):
        """Replace the variant set.

        An aggregate stock move lands one product-level StockMovement; a
        constant-total redistribution lands one per variant whose active
        contribution moved. Creation is the opening balance: ledger-exempt.
        """
        # Product before variants. Omitted stocks resolve against these locked
        # rows; only rows about to be deleted are later raised to FOR UPDATE.
        locked_product = None
        if not opening:
            locked_product = Product.objects.select_for_update(no_key=True).get(
                pk=product.pk
            )
        existing = (
            list(product.variants.select_for_update(no_key=True).order_by("id"))
            if not opening
            else list(product.variants.all())
        )
        by_name = {row.name.strip().lower(): row for row in existing}
        target_stock = self._requested_active_stock(variants, by_name)
        pending_new = {}

        if not opening:
            # A variant-less product's sellable balance is its legacy
            # column; adding its first variant at the same quantity is
            # not a restock and must not ledger a phantom delta.
            current_stock = (
                sum(row.stock for row in existing if row.is_active)
                if existing
                else locked_product.stock
            )
            delta = target_stock - current_stock
            if delta:
                self._mint_movement(
                    product, variant=None, delta=delta, stock_after=target_stock
                )
                if target_stock > 0 and current_stock <= 0:
                    # New back-in-stock episode (#241): bump the cycle the
                    # durable enqueue keys on, atomically (a variant-less
                    # product holds no variant locks to serialize this).
                    Product.objects.filter(pk=product.pk).update(
                        restock_cycle=F("restock_cycle") + 1
                    )
                    product.refresh_from_db(fields=["restock_cycle"])
                    Product.register_back_in_stock_release(product)
                elif target_stock == 0 and current_stock > 0:
                    Product._rearm_restock_notifications(product)
            elif existing:
                # Constant total: no product-level row (its delta would be
                # zero), but every variant whose active contribution moved
                # still ledgers its own signed delta. A variant-less
                # product's first variant at the legacy quantity is a
                # migration, not a redistribution, and ledgers nothing.
                ready, pending_new = self._redistribution_plan(
                    variants, existing, by_name
                )
                for row, move_delta, stock_after in ready:
                    self._mint_movement(
                        product,
                        variant=row,
                        delta=move_delta,
                        stock_after=stock_after,
                    )

        # Reconcile by case-insensitive name IN PLACE: retained rows keep
        # their identity, so cart lines (CASCADE) and order/movement
        # references stay valid across a catalogue edit. Rows the
        # submitted set drops are retired (is_active=False) when still
        # referenced, deleted only when nothing points at them.
        claimed_ids = set()
        for index, payload in enumerate(variants):
            fields = {key: value for key, value in payload.items() if key != "id"}
            key = fields.get("name", "").strip().lower()
            target = by_name.get(key)
            if target is not None and target.id not in claimed_ids:
                claimed_ids.add(target.id)
                for field_name, value in fields.items():
                    setattr(target, field_name, value)
                target.save()
            else:
                created = ProductVariant.objects.create(product=product, **fields)
                claimed_ids.add(created.id)
                pending = pending_new.pop(index, None)
                if pending is not None:
                    move_delta, stock_after = pending
                    self._mint_movement(
                        product,
                        variant=created,
                        delta=move_delta,
                        stock_after=stock_after,
                    )
        unclaimed = [old for old in existing if old.id not in claimed_ids]
        # Lock what looks deletable, then look again: a reference committed
        # since the first look is seen, and none can commit after the lock.
        doomed = {old.id for old in unclaimed if not self._is_referenced(old)}
        lock_variants_for_delete(doomed)
        for old in unclaimed:
            if old.id not in doomed or self._is_referenced(old):
                old.is_active = False
                old.save(update_fields=["is_active"])
            else:
                old.delete()
