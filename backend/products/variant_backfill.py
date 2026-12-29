"""Variant authority backfill, shared by migrations 0033/0034 and the
``backfill_variants`` command.

Model classes are arguments so migrations pass historical ones. Every unit of
work commits on its own under the product lock: safe to interrupt and rerun,
and safe while the application writes.
"""

import itertools
import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Exists, Min, OuterRef, Subquery
from django.utils.text import slugify

from .models import lock_catalogue_aggregates

logger = logging.getLogger("products.variant_backfill")

_CHUNK = 500
DEFAULT_VARIANT_NAME = "Default"


def _locked_product(Product, pk, alias):
    lock_catalogue_aggregates()
    return (
        Product.objects.using(alias)
        .select_for_update(no_key=True)
        .filter(pk=pk)
        .first()
    )


def pool_variant_images(Variant, Product, Image, *, alias, relink):
    """Point each variant's image at a pool row for its legacy file.

    The legacy column is left alone: old code still reads it. An existing pool
    row for the same file is reused. ``relink=False`` skips such variants
    altogether: they were pooled before, and staff may since have removed the
    photo on purpose.
    """
    pending = (
        Variant.objects.using(alias)
        .filter(image__isnull=True)
        .exclude(legacy_image="")
        .exclude(legacy_image__isnull=True)
    )
    for pk, product_id in list(pending.order_by("pk").values_list("pk", "product_id")):
        with transaction.atomic(using=alias):
            _locked_product(Product, product_id, alias)
            variant = pending.select_for_update().filter(pk=pk).first()
            if variant is None:
                continue
            name = variant.legacy_image.name
            pooled = (
                Image.objects.using(alias)
                .filter(product_id=variant.product_id, image=name)
                .order_by("pk")
                .first()
            )
            if pooled is not None and not relink:
                continue
            if pooled is None:
                pooled = Image.objects.using(alias).create(
                    product_id=variant.product_id,
                    image=name,
                    alt_text=(variant.name or "")[:160],
                )
            variant.image_id = pooled.pk
            variant.save(using=alias, update_fields=["image"])


def _sku_candidates(Variant, product):
    """Mirror ProductVariant._sku_candidates for historical models."""
    max_length = Variant._meta.get_field("sku").max_length
    product_slug = product.slug or f"product-{product.pk}"
    base = f"{product_slug}-{slugify(DEFAULT_VARIANT_NAME)}"
    yield base[:max_length]
    for suffix in itertools.count(2):
        marker = f"-{suffix}"
        yield f"{base[: max_length - len(marker)]}{marker}"


def _variant_price(product):
    # No price is a refusal at checkout; zero or negative must never be charged.
    if product.price is not None and product.price > 0:
        return product.price
    logger.warning(
        "product %s has no positive legacy price; its variant is left unpriced",
        product.pk,
    )
    return None


def _variant_size(Variant, product):
    if not product.size:
        return None
    field = Variant._meta.get_field("size_value")
    if product.size >= 10 ** (field.max_digits - field.decimal_places):
        logger.warning(
            "product %s: legacy size %s does not fit size_value; left blank",
            product.pk,
            product.size,
        )
        return None
    return Decimal(product.size)


def _create_default_variant(Variant, product, alias):
    price = _variant_price(product)
    size = _variant_size(Variant, product)
    for sku in _sku_candidates(Variant, product):
        try:
            with transaction.atomic(using=alias):
                Variant.objects.using(alias).create(
                    product_id=product.pk,
                    name=DEFAULT_VARIANT_NAME,
                    sku=sku,
                    price=price,
                    stock=product.stock,
                    size_value=size,
                    size_unit="ml" if size is not None else "",
                    weight_grams=product.weight_grams,
                )
            return
        except IntegrityError as exc:
            if "sku" not in str(exc):
                raise


def create_default_variants(Variant, Product, *, alias):
    """Give every variant-less product one variant carrying its legacy values."""
    ids = list(
        Product.objects.using(alias)
        .filter(variants__isnull=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for pk in ids:
        with transaction.atomic(using=alias):
            product = _locked_product(Product, pk, alias)
            if (
                product is None
                or Variant.objects.using(alias).filter(product_id=pk).exists()
            ):
                continue
            _create_default_variant(Variant, product, alias)


def adopt_product_images(Product, *, alias):
    """Give photos uploaded by pre-gallery code their row. Live models only."""
    uncovered = (
        Product.objects.using(alias)
        .exclude(image="")
        .exclude(image=None)
        .exclude(images__is_primary=True)
    )
    for pk in list(uncovered.order_by("pk").values_list("pk", flat=True)):
        with transaction.atomic(using=alias):
            product = _locked_product(Product, pk, alias)
            if product is not None:
                product.adopt_image_into_gallery()


def refresh_aggregates(Variant, Product, *, alias):
    """Recompute the catalogue columns of every product from its variants."""
    ids = list(Product.objects.using(alias).order_by("pk").values_list("pk", flat=True))
    rows = Variant.objects.using(alias).filter(product=OuterRef("pk"))
    active = rows.filter(is_active=True)
    min_price = active.values("product").annotate(value=Min("price")).values("value")
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start : start + _CHUNK]
        with transaction.atomic(using=alias):
            lock_catalogue_aggregates()
            products = Product.objects.using(alias).filter(pk__in=chunk)
            # Lock first: the UPDATE's subqueries must see committed variants.
            list(products.select_for_update(no_key=True).order_by("pk"))
            products.update(
                has_variants=Exists(rows),
                has_active_variants=Exists(active),
                variant_min_price=Subquery(min_price),
            )
