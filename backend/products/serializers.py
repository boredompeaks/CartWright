from rest_framework import serializers

from common.money import quantize_money

from .models import ProductVariant, products


# task: T-20261120-009 — products may not import orders.serializers.MoneyField
# (the layer map allows no products -> orders edge), so a derived money value
# leaves through the same 2-dp representation that field publishes.
def _money_string(value):
    return f"{quantize_money(value):f}"


class _ProductVariantSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductVariant
        fields = [
            "id",
            "name",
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
            "price": {"required": False, "allow_null": True},
        }


class ProductSerializer(serializers.ModelSerializer):
    """Public product surface: an explicit whitelist instead of ``__all__``, so
    future model columns are never auto-exposed; the field set is pinned by a
    test.

    ``price`` and ``stock`` are variant-derived, never read off the legacy
    product columns: the variant table is the authority for the payload.
    """

    # task: T-20261120-009
    price = serializers.SerializerMethodField()
    stock = serializers.SerializerMethodField()
    in_stock = serializers.SerializerMethodField()
    variant_count = serializers.SerializerMethodField()
    variants = serializers.SerializerMethodField()

    class Meta:
        model = products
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
        ]

    def _active_variants(self, obj):
        return [variant for variant in obj.variants.all() if variant.is_active]

    def _visible_variants(self, obj):
        variants = list(obj.variants.all())
        if self.context.get("staff"):
            return variants
        return [variant for variant in variants if variant.is_active]

    def get_price(self, obj):
        prices = [variant.price for variant in self._active_variants(obj)]
        prices = [price for price in prices if price is not None]
        return _money_string(min(prices)) if prices else None

    def get_stock(self, obj):
        return sum(variant.stock for variant in self._active_variants(obj))

    def get_in_stock(self, obj):
        return self.get_stock(obj) > 0

    def get_variant_count(self, obj):
        return len(self._visible_variants(obj))

    def get_variants(self, obj):
        return _ProductVariantSerializer(self._visible_variants(obj), many=True).data


class _ProductWriteSerializer(serializers.ModelSerializer):
    """Staff write surface: the same product fields plus nested ``variants``.

    A create or update that names ``variants`` replaces the set and must name
    at least one; a create that omits the key keeps the legacy client working
    by minting one default variant from the submitted price/stock.
    """

    # task: T-20261120-009
    variants = _ProductVariantSerializer(many=True, required=False, allow_empty=False)

    class Meta:
        model = products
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
        # A REST write of `stock` on an existing row would bypass the ledger, so
        # updates expose it read-only; creation's opening balance stays writable.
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

    def create(self, validated_data):
        variants = validated_data.pop("variants", None)
        product = super().create(validated_data)
        if variants is None:
            ProductVariant.objects.create(
                product=product,
                name="Default",
                price=product.price,
                stock=product.stock,
            )
        else:
            self._replace_variants(product, variants)
        return product

    def update(self, instance, validated_data):
        variants = validated_data.pop("variants", None)
        instance = super().update(instance, validated_data)
        if variants is not None:
            self._replace_variants(instance, variants)
        return instance

    @staticmethod
    def _replace_variants(product, variants):
        """Replace the set, then refresh the legacy columns as a write-through
        cache so a later product-level save cannot resurrect a stale value."""
        product.variants.all().delete()
        for payload in variants:
            ProductVariant.objects.create(product=product, **payload)
        active = [variant for variant in product.variants.all() if variant.is_active]
        product.price = min(
            (variant.price for variant in active if variant.price is not None),
            default=product.price,
        )
        product.stock = sum(variant.stock for variant in active)
        products.objects.filter(pk=product.pk).update(
            price=product.price, stock=product.stock
        )
