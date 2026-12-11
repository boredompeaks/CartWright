# task: #121 — production variant backfill (migration-only slice).
#
# 0016 added variant authority fields with no data backfill, so a product
# with zero variant rows had no variant to sell from once legacy columns
# stop being read. This migration creates ONE sole active variant for every
# such product, mirroring its legacy price/stock explicitly (a NULL variant
# price would inherit the product price and stay unsellable under variant
# authority). Products that already have any variant row — even an inactive
# one — are untouched: that is the serializer's zero-rows legacy distinction,
# not an active-variant filter. No authority flip happens here.
#
# Reverse is a documented no-op: staff may have edited the backfilled rows
# after this ran, so deleting them on reverse would destroy those edits.
# Rolling the code back keeps the rows harmless (legacy reads ignore them);
# removing them is a deliberate, reviewed decision, not a migration reverse.

from django.db import IntegrityError, migrations, transaction
from django.utils.text import slugify

_BACKFILL_VARIANT_NAME = "Default"


def _sku_candidates(variant_model, product, name):
    """Mirror ProductVariant._sku_candidates (historical models have no
    custom save): candidates inside the column bound, suffix walk from 2."""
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


def backfill_default_variants(apps, schema_editor):
    """Create the sole default variant for each zero-variant product.

    Idempotent: the ``variants__isnull`` filter plus a per-product re-check
    mean a rerun creates nothing. Each insert runs in its own savepoint and
    retries only SKU collisions, exactly like ProductVariant.save, so a
    blank-SKU candidate already taken elsewhere walks to the next suffix
    instead of aborting the migration. A duplicate case-insensitive name
    cannot occur: the product had no rows to collide with "Default".

    Deployment race: migrations run before the old backend restarts, so a
    payment or staff PATCH can commit between candidate selection and the
    insert. Each product row is therefore locked (``select_for_update``,
    in id order) and re-read under the lock — variants re-checked and
    price/stock copied from the locked row — with the lock held through
    the insert (to the migration commit). Writers that lock or update the
    parent row (payment capture, product PATCH) serialise on it. A
    standalone variant-admin write does not take the parent lock, so
    pause catalogue writes for the migration window.
    """
    product_model = apps.get_model("products", "products")
    variant_model = apps.get_model("products", "ProductVariant")
    alias = schema_editor.connection.alias
    candidate_ids = list(
        product_model.objects.using(alias)
        .filter(variants__isnull=True)
        .order_by("id")
        .values_list("pk", flat=True)
    )
    for pk in candidate_ids:
        with transaction.atomic(using=alias):
            # no_key: FOR NO KEY UPDATE still blocks price/stock writers and
            # deletion, but does not conflict with FOR KEY SHARE taken by
            # cart-row FK checks, avoiding a cart-merge lock cycle.
            product = (
                product_model.objects.using(alias)
                .select_for_update(no_key=True)
                .get(pk=pk)
            )
            if variant_model.objects.using(alias).filter(product=product).exists():
                continue
            for candidate in _sku_candidates(
                variant_model, product, _BACKFILL_VARIANT_NAME
            ):
                variant = variant_model(
                    product=product,
                    name=_BACKFILL_VARIANT_NAME,
                    sku=candidate,
                    price=product.price,
                    stock=product.stock,
                    is_active=True,
                )
                try:
                    with transaction.atomic(using=alias):
                        variant.save(using=alias)
                except IntegrityError as exc:
                    if "sku" not in str(exc):
                        raise
                    continue
                break


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0018_products_safety_stock"),
    ]

    operations = [
        migrations.RunPython(backfill_default_variants, migrations.RunPython.noop),
    ]
