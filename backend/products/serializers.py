from collections.abc import Mapping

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


class BulkPricePreviewSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    current_price = serializers.CharField(allow_null=True)
    resulting_price = serializers.CharField()


class BulkPriceResponseSerializer(serializers.Serializer):
    updated = BulkPriceUpdatedSerializer(many=True)
    dry_run = serializers.BooleanField(required=False)
    preview = BulkPricePreviewSerializer(
        many=True, required=False, help_text="Only with `dry_run`: nothing was written."
    )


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


class BulkStockPreviewSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    variant_id = serializers.IntegerField(allow_null=True)
    delta = serializers.IntegerField()
    current_stock = serializers.IntegerField()
    resulting_stock = serializers.IntegerField()


class BulkStockResponseSerializer(serializers.Serializer):
    adjusted = BulkStockAdjustedSerializer(many=True)
    dry_run = serializers.BooleanField(required=False)
    preview = BulkStockPreviewSerializer(
        many=True, required=False, help_text="Only with `dry_run`: nothing was written."
    )


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ["id", "image", "alt_text", "position", "is_primary"]
        read_only_fields = fields


@extend_schema_field({"type": "string", "nullable": True})
class VariantImageField(serializers.PrimaryKeyRelatedField):
    """Read a pool image as its URL."""

    def __init__(self, **kwargs):
        kwargs.setdefault("queryset", ProductImage.objects.all())
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        super().__init__(**kwargs)

    def to_representation(self, value):
        if value is None:
            return None
        pk = getattr(value, "pk", None)
        pool = self.context.get("variant_images") if self.context else None
        pool_image = pool.get(pk) if pool and pk is not None else None
        if pool_image is None:
            if isinstance(value, ProductImage):
                pool_image = value
            elif pk is not None:
                pool_image = ProductImage.objects.filter(pk=pk).first()
        if pool_image is None or not pool_image.image:
            return None
        try:
            return pool_image.image.url
        except ValueError:
            return None


class _ProductVariantSerializer(serializers.ModelSerializer):
    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        allow_null=True,
        validators=[NON_NEGATIVE_PRICE],
    )
    image = VariantImageField()
    _ALLOWED_KEYS = frozenset(
        {
            "id",
            "name",
            "sku",
            "price",
            "stock",
            "is_active",
            "position",
            "size_value",
            "size_unit",
            "weight_grams",
            "image",
        }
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
            "weight_grams",
        ]
        # A blank SKU is generated on save and a NULL price means "no variant
        # price", exactly as the model's own contract reads.
        extra_kwargs = {
            "sku": {"required": False, "allow_blank": True},
        }

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - self._ALLOWED_KEYS)
            if unknown:
                errors = {
                    key: [
                        "Tax fields belong on the product, not the variant."
                        if key in ("tax_code", "hsn_code")
                        else "Unknown field."
                    ]
                    for key in unknown
                }
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class _ProductVariantWriteSerializer(serializers.ModelSerializer):
    """Nested variant write surface: pool image is a ProductImage primary key."""

    price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        allow_null=True,
        validators=[NON_NEGATIVE_PRICE],
    )
    image = serializers.PrimaryKeyRelatedField(
        queryset=ProductImage.objects.all(),
        required=False,
        allow_null=True,
    )
    _ALLOWED_KEYS = _ProductVariantSerializer._ALLOWED_KEYS

    class Meta:
        model = ProductVariant
        fields = _ProductVariantSerializer.Meta.fields
        extra_kwargs = _ProductVariantSerializer.Meta.extra_kwargs

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - self._ALLOWED_KEYS)
            if unknown:
                errors = {
                    key: [
                        "Tax fields belong on the product, not the variant."
                        if key in ("tax_code", "hsn_code")
                        else "Unknown field."
                    ]
                    for key in unknown
                }
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class ProductSerializer(serializers.ModelSerializer):
    """Public product surface: an explicit whitelist instead of ``__all__``, so
    future model columns are never auto-exposed; the field set is pinned by a
    test.

    ``price`` and ``stock`` are strictly variant-derived (active variants
    only); the legacy product columns are never a read fallback.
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
            "stock",
            "category",
            "image",
            "created_at",
            "in_stock",
            "variant_count",
            "variants",
            "gallery",
        ]

    def _active_variants(self, obj):
        return [variant for variant in obj.variants.all() if variant.is_active]

    def _visible_variants(self, obj):
        variants = list(obj.variants.all())
        if self.context.get("staff"):
            return variants
        return [variant for variant in variants if variant.is_active]

    @extend_schema_field({"type": "string", "nullable": True})
    def get_price(self, obj):
        # Strictly variant-derived: no legacy product-column fallback.
        prices = [variant.price for variant in self._active_variants(obj)]
        prices = [price for price in prices if price is not None]
        return _money_string(min(prices)) if prices else None

    @extend_schema_field(OpenApiTypes.INT)
    def get_stock(self, obj):
        return sum(variant.stock for variant in self._active_variants(obj))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_in_stock(self, obj):
        return self.get_stock(obj) > 0

    @extend_schema_field(OpenApiTypes.INT)
    def get_variant_count(self, obj):
        return len(self._visible_variants(obj))

    @extend_schema_field(_ProductVariantSerializer(many=True))
    def get_variants(self, obj):
        # Resolve variant pool images from the product's prefetched gallery
        # (one read per product) instead of one query per variant.
        variant_images = {image.pk: image for image in obj.images.all()}
        context = {**self.context, "variant_images": variant_images}
        return _ProductVariantSerializer(
            self._visible_variants(obj), many=True, context=context
        ).data

    @extend_schema_field(ProductImageSerializer(many=True))
    def get_gallery(self, obj):
        return ProductImageSerializer(obj.images.all(), many=True).data


class _ProductWriteSerializer(serializers.ModelSerializer):
    """Staff write surface: product identity, photo and variants.

    Strict cutover: product-level price/stock/size/weight/tax keys and any
    unknown key are rejected with 400. Variants are required on create and
    may be replaced on update; a create without them is never minted a default.
    """

    _REJECTED_KEYS = frozenset(
        {"price", "stock", "size", "weight_grams", "tax_code", "hsn_code"}
    )
    _ALLOWED_KEYS = frozenset(
        {"name", "slug", "description", "category", "image", "variants"}
    )

    variants = _ProductVariantWriteSerializer(
        many=True, required=False, allow_empty=False
    )

    class Meta:
        model = Product
        fields = [
            "id",
            "name",
            "slug",
            "description",
            "category",
            "image",
            "created_at",
            "variants",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance is None:
            self.fields["variants"].required = True

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = sorted(set(data.keys()) - self._ALLOWED_KEYS)
            if unknown:
                errors = {}
                for key in unknown:
                    if key in self._REJECTED_KEYS:
                        errors[key] = [
                            "This field is not accepted on the product; "
                            "set it on a variant."
                        ]
                    else:
                        errors[key] = ["Unknown field."]
                raise serializers.ValidationError(errors)
            variants = data.get("variants")
            if isinstance(variants, list):
                variant_errors = []
                allowed = _ProductVariantWriteSerializer._ALLOWED_KEYS
                for index, variant in enumerate(variants):
                    if not isinstance(variant, Mapping):
                        continue
                    for key in sorted(set(variant.keys()) - allowed):
                        if key in ("tax_code", "hsn_code"):
                            message = (
                                "tax fields belong on the product, not the variant."
                            )
                        else:
                            message = "unknown field."
                        variant_errors.append(f"variants[{index}].{key}: {message}")
                if variant_errors:
                    raise serializers.ValidationError({"variants": variant_errors})
        return super().to_internal_value(data)

    def validate_variants(self, variants):
        names = set()
        product = self.instance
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
            image = variant.get("image")
            if image is not None and (
                product is None or image.product_id != product.pk
            ):
                raise serializers.ValidationError(
                    "Variant image must belong to this product's image pool."
                )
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

    def validate(self, attrs):
        # task: T-20261206-001 — aggregate variant stock is the sellable
        # quantity, so changing it is an inventory adjustment, not a
        # catalogue-metadata edit. Post-flip the gate is PER VARIANT: a
        # redistribution between variants at constant total still moves
        # checkout sellable stock, so any active per-name stock change
        # (add/remove/retire included) requires inventory.adjust.
        variants = attrs.get("variants")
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
        if not variants:
            raise serializers.ValidationError(
                {"variants": ["At least one variant is required."]}
            )
        product = super().create(validated_data)
        product.mirror_image_into_gallery()
        self._replace_variants(product, variants, opening=True)
        return product

    def update(self, instance, validated_data):
        variants = validated_data.pop("variants", None)
        if variants is not None:
            # Before the product row lock taken by Product.save(): the nested
            # variant writes below re-enter this same transaction-scoped lock.
            lock_catalogue_aggregates()
        writes_image = "image" in validated_data
        if writes_image:
            replaced = self._lock_replaced_image(instance, validated_data["image"])
        instance = super().update(instance, validated_data)
        if variants is not None:
            self._replace_variants(instance, variants)
        if writes_image:
            # After the variants: dropping a row nulls the variant photos on it.
            instance.mirror_image_into_gallery(replaced)
        return instance

    @staticmethod
    def _lock_replaced_image(product, upload):
        """The stored ``image`` this write replaces, read under the product row
        lock: ``product`` was loaded before it and may name an older file."""
        replaced = (
            Product.objects.select_for_update(no_key=True)
            .values_list("image", flat=True)
            .get(pk=product.pk)
        )
        rows = ProductImage.objects.filter(product=product)
        if (
            upload
            and not rows.filter(is_primary=True).exists()
            and rows.count() >= ProductImage.MAX_PER_PRODUCT
        ):
            raise serializers.ValidationError(
                {
                    "image": [
                        "A product can have at most "
                        f"{ProductImage.MAX_PER_PRODUCT} images."
                    ]
                }
            )
        return replaced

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
        if not opening:
            Product.objects.select_for_update(no_key=True).get(pk=product.pk)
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
            # Variant authority: the baseline is the existing active sum; a
            # variant-less product has no sellable stock (no legacy fallback).
            current_stock = sum(row.stock for row in existing if row.is_active)
            delta = target_stock - current_stock
            if delta:
                self._mint_movement(
                    product, variant=None, delta=delta, stock_after=target_stock
                )
                if target_stock > 0 and current_stock <= 0:
                    # New back-in-stock episode: bump the cycle the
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
