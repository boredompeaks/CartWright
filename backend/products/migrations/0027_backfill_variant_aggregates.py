"""Backfill Product variant-derived catalogue columns (#354).

Derived state is recomputed from the variant rows, never incremented, so a
partial or repeated apply converges on the same values. Products with no
variant rows keep the field defaults; the catalogue applies their legacy
price fallback when reading.

Rolling deploy: old code does not maintain these columns, so pause catalogue
and variant writes while this runs and deploy the new code before re-enabling
them (the 0019 runbook precedent). The final check fails loudly instead of
committing stale values; reversing to 0026 and re-applying repairs a window
that was committed by old code.

Reverse is a no-op: the fields are dropped by reversing 0026, and the values
are reproducible from the rows this migration reads.
"""

from django.db import migrations, models

_BATCH = 1000


def _chunks(values, size=_BATCH):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _stale_aggregate(Product, ProductVariant, alias, product_ids):
    """True when a stored aggregate disagrees with the rows, in one snapshot."""
    variant_rows = ProductVariant.objects.using(alias).filter(
        product=models.OuterRef("pk")
    )
    active_rows = variant_rows.filter(is_active=True)
    min_price = (
        active_rows.values("product")
        .annotate(value=models.Min("price"))
        .values("value")
    )
    for chunk in _chunks(product_ids):
        rows = (
            Product.objects.using(alias)
            .filter(pk__in=chunk)
            .annotate(
                live_any=models.Exists(variant_rows),
                live_active=models.Exists(active_rows),
                live_min=models.Subquery(min_price),
            )
            .values_list(
                "has_variants",
                "live_any",
                "has_active_variants",
                "live_active",
                "variant_min_price",
                "live_min",
            )
        )
        for stored in rows:
            if tuple(stored[0::2]) != tuple(stored[1::2]):
                return True
    return False


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Product = apps.get_model("products", "Product")
    ProductVariant = apps.get_model("products", "ProductVariant")

    rows = list(
        ProductVariant.objects.using(alias)
        .values("product_id")
        .order_by()
        .annotate(
            active=models.Count("id", filter=models.Q(is_active=True)),
            min_price=models.Min("price", filter=models.Q(is_active=True)),
        )
    )
    product_ids = [row["product_id"] for row in rows]
    # Preflight: the product FK is the group key, so a duplicate id would
    # mean two aggregate rows claim one product and the last write wins.
    if len(product_ids) != len(set(product_ids)):
        raise RuntimeError("variant aggregate produced duplicate product rows")

    for row in rows:
        Product.objects.using(alias).filter(pk=row["product_id"]).update(
            has_variants=True,
            has_active_variants=row["active"] > 0,
            variant_min_price=row["min_price"],
        )

    if _stale_aggregate(Product, ProductVariant, alias, product_ids):
        raise RuntimeError(
            "backfill left stale aggregates: a variant write committed during "
            "the migration. Pause writes, then reverse to 0026 and re-apply."
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0026_product_has_active_variants_product_has_variants_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill, noop),
    ]
