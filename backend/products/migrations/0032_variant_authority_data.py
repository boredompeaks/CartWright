# Variant authority cutover — data.
#
# Forward: pool every variant image and give each variant-less product a
# "Default" variant (products/variant_backfill.py). Non-atomic, one short
# transaction per row: an interrupted run is finished by rerunning migrate.
#
# Reverse: restore the legacy image column from the pool row and drop the FK.
# Pool rows and default variants are kept (staff may have edited them), and a
# later forward run reuses them.

from django.db import migrations, transaction

from products import variant_backfill


def _models(apps):
    return (
        apps.get_model("products", "ProductVariant"),
        apps.get_model("products", "Product"),
    )


def forward_variant_cutover(apps, schema_editor):
    alias = schema_editor.connection.alias
    image_model = apps.get_model("products", "ProductImage")
    variant_backfill.pool_variant_images(
        *_models(apps), image_model, alias=alias, relink=True
    )
    variant_backfill.create_default_variants(*_models(apps), alias=alias)


def reverse_variant_cutover(apps, schema_editor):
    alias = schema_editor.connection.alias
    Variant = apps.get_model("products", "ProductVariant")
    pooled = Variant.objects.using(alias).filter(image__isnull=False)
    for pk in list(pooled.order_by("pk").values_list("pk", flat=True)):
        with transaction.atomic(using=alias):
            variant = pooled.select_for_update().filter(pk=pk).first()
            if variant is None:
                continue
            variant.legacy_image = variant.image.image.name
            variant.image_id = None
            variant.save(using=alias, update_fields=["legacy_image", "image"])


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("products", "0031_variant_authority_schema"),
    ]

    operations = [
        migrations.RunPython(forward_variant_cutover, reverse_variant_cutover),
    ]
