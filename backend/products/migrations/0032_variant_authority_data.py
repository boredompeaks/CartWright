# Variant authority cutover — data.
#
# Forward (idempotent, chunked):
#   1. Every existing ProductVariant.legacy_image file is copied into the
#      product's ProductImage pool (same storage name; no file I/O) and the new
#      variant.image FK points at that pool row. legacy_image is cleared.
#   2. Every Product with zero ProductVariant rows gets a single active
#      "Default" variant carrying the legacy product price/stock/size/weight.
#
# Reverse:
#   * Restores variant.legacy_image from the pool row's image name and clears
#     variant.image; the pool rows are kept (deleting them could destroy staff
#     uploads made after forward). The backfilled default variants are kept on
#     reverse (same policy as 0019: staff may have edited them since).

import itertools
from decimal import Decimal

from django.db import IntegrityError, migrations, transaction
from django.utils.text import slugify

_CHUNK = 500
_BACKFILL_VARIANT_NAME = "Default"


def _chunks(values, size=_CHUNK):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _sku_candidates(variant_model, product, name):
    """Mirror ProductVariant._sku_candidates for historical models."""
    max_length = variant_model._meta.get_field("sku").max_length
    product_slug = product.slug or f"product-{product.pk}"
    name_slug = slugify(name) or "variant"
    base = f"{product_slug}-{name_slug}"
    yield base[:max_length]
    suffix = 2
    while True:
        marker = f"-{suffix}"
        yield f"{base[: max_length - len(marker)]}{marker}"
        suffix += 1


def _move_variant_images(apps, schema_editor):
    alias = schema_editor.connection.alias
    Variant = apps.get_model("products", "ProductVariant")
    Image = apps.get_model("products", "ProductImage")
    ids = list(
        Variant.objects.using(alias)
        .exclude(legacy_image="")
        .exclude(legacy_image__isnull=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for chunk in _chunks(ids):
        for pk in chunk:
            with transaction.atomic(using=alias):
                variant = (
                    Variant.objects.using(alias)
                    .select_for_update()
                    .filter(pk=pk)
                    .first()
                )
                if (
                    variant is None
                    or variant.image_id is not None
                    or not variant.legacy_image
                ):
                    continue
                pool_image = Image.objects.using(alias).create(
                    product_id=variant.product_id,
                    image=variant.legacy_image.name,
                    alt_text=(variant.name or "")[:160],
                    position=0,
                    is_primary=False,
                )
                variant.image_id = pool_image.pk
                variant.legacy_image = ""
                variant.save(using=alias, update_fields=["image", "legacy_image"])


def _backfill_default_variants(apps, schema_editor):
    alias = schema_editor.connection.alias
    Product = apps.get_model("products", "Product")
    Variant = apps.get_model("products", "ProductVariant")
    ids = list(
        Product.objects.using(alias)
        .filter(variants__isnull=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for chunk in _chunks(ids):
        for pk in chunk:
            with transaction.atomic(using=alias):
                product = (
                    Product.objects.using(alias)
                    .select_for_update()
                    .filter(pk=pk)
                    .first()
                )
                if product is None:
                    continue
                if Variant.objects.using(alias).filter(product_id=pk).exists():
                    continue
                candidates = _sku_candidates(Variant, product, _BACKFILL_VARIANT_NAME)
                first = next(candidates)
                for candidate in itertools.chain((first,), candidates):
                    variant = Variant(
                        product_id=pk,
                        name=_BACKFILL_VARIANT_NAME,
                        sku=candidate,
                        price=product.price,
                        stock=product.stock,
                        is_active=True,
                        position=0,
                        size_value=(
                            Decimal(product.size) if product.size is not None else None
                        ),
                        size_unit="",
                        weight_grams=product.weight_grams,
                    )
                    try:
                        with transaction.atomic(using=alias):
                            variant.save(using=alias)
                    except IntegrityError as exc:
                        if "sku" not in str(exc):
                            raise
                        continue
                    break


def forward_variant_cutover(apps, schema_editor):
    _move_variant_images(apps, schema_editor)
    _backfill_default_variants(apps, schema_editor)


def reverse_variant_cutover(apps, schema_editor):
    alias = schema_editor.connection.alias
    Variant = apps.get_model("products", "ProductVariant")
    Image = apps.get_model("products", "ProductImage")
    ids = list(
        Variant.objects.using(alias)
        .filter(image__isnull=False)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for chunk in _chunks(ids):
        for pk in chunk:
            with transaction.atomic(using=alias):
                variant = (
                    Variant.objects.using(alias)
                    .select_for_update()
                    .filter(pk=pk)
                    .first()
                )
                if variant is None or variant.image_id is None:
                    continue
                pool_image = (
                    Image.objects.using(alias).filter(pk=variant.image_id).first()
                )
                if pool_image is not None and pool_image.image:
                    variant.legacy_image = pool_image.image.name
                variant.image_id = None
                variant.save(using=alias, update_fields=["legacy_image", "image"])


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0031_variant_authority_schema"),
    ]

    operations = [
        migrations.RunPython(forward_variant_cutover, reverse_variant_cutover),
    ]
