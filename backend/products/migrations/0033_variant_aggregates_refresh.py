# 0032 creates variants through historical models, which skip the catalogue
# aggregate upkeep. Separate from 0032 so databases that already ran it are
# repaired too.

from django.db import migrations

from products import variant_backfill


def forward(apps, schema_editor):
    variant_backfill.refresh_aggregates(
        apps.get_model("products", "ProductVariant"),
        apps.get_model("products", "Product"),
        alias=schema_editor.connection.alias,
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("products", "0032_variant_authority_data"),
    ]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
