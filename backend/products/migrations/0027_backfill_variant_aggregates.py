"""Backfill Product variant-derived catalogue columns (#354).

Derived state is recomputed from the variant rows, never incremented, so a
partial or repeated apply converges on the same values. Products with no
variant rows keep the field defaults; the catalogue applies their legacy
price fallback when reading.

Rolling deploy: old code does not maintain these columns, so pause catalogue
and variant writes while this runs and deploy the new code before re-enabling
them (the 0019 runbook precedent). The repair pass reads the live rows again
and the final check compares every product in one snapshot, so a window that
committed stale values fails loudly instead of being certified.

Reverse is a no-op: the fields are dropped by reversing 0026, and the values
are reproducible from the rows this migration reads.
"""

from django.db import migrations, models


def _aggregates(ProductVariant, alias):
    variant_rows = ProductVariant.objects.using(alias).filter(
        product=models.OuterRef("pk")
    )
    active_rows = variant_rows.filter(is_active=True)
    min_price = (
        active_rows.values("product")
        .annotate(value=models.Min("price"))
        .values("value")
    )
    return {
        "live_any": models.Exists(variant_rows),
        "live_active": models.Exists(active_rows),
        "live_min": models.Subquery(min_price),
    }


def _sync(Product, ProductVariant, alias):
    """Repair both directions from the live rows (first variant, last delete)."""
    aggregates = _aggregates(ProductVariant, alias)
    queryset = Product.objects.using(alias).annotate(**aggregates)
    queryset.filter(live_any=True).update(
        has_variants=True,
        has_active_variants=aggregates["live_active"],
        variant_min_price=aggregates["live_min"],
    )
    queryset.filter(live_any=False).exclude(
        has_variants=False,
        has_active_variants=False,
        variant_min_price__isnull=True,
    ).update(
        has_variants=False,
        has_active_variants=False,
        variant_min_price=None,
    )


def _stale(Product, ProductVariant, alias):
    """One statement over every product: stored vs live in a single snapshot."""
    rows = (
        Product.objects.using(alias)
        .annotate(**_aggregates(ProductVariant, alias))
        .values_list(
            "has_variants",
            "live_any",
            "has_active_variants",
            "live_active",
            "variant_min_price",
            "live_min",
        )
    )
    return any(tuple(row[0::2]) != tuple(row[1::2]) for row in rows)


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Product = apps.get_model("products", "Product")
    ProductVariant = apps.get_model("products", "ProductVariant")

    _sync(Product, ProductVariant, alias)
    if _stale(Product, ProductVariant, alias):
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
