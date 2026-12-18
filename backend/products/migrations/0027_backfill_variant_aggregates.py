"""Backfill Product variant-derived catalogue columns (#354).

Derived state is recomputed from the variant rows, never incremented, so a
partial or repeated apply converges on the same values. Products with no
variant rows keep the field defaults; the catalogue applies their legacy
price fallback when reading.

Reverse is a no-op: the fields are dropped by reversing 0026, and the values
are reproducible from the rows this migration reads.
"""

from django.db import migrations, models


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

    # Every product with variant rows must have been visited; a miss would
    # leave the catalogue hiding or mispricing it.
    expected = (
        ProductVariant.objects.using(alias).values("product_id").distinct().count()
    )
    if Product.objects.using(alias).filter(pk__in=product_ids).count() != expected:
        raise RuntimeError("backfill did not reach every product with variants")


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0026_product_has_active_variants_product_has_variants_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill, noop),
    ]
