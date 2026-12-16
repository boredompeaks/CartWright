# F7 — pg_trgm search support. Indexes are created by a vendor-guarded
# RunPython (the common 0013 precedent) instead of model Meta: a GinIndex
# in Meta would be emitted by AddIndex on SQLite test databases, where
# GIN does not exist. The extension install mirrors TrigramExtension but
# its reverse is a no-op: migration-rewind tests run the HEAD catalogue
# views against a schema rewound below this migration, and
# similarity()/%% need the extension present there (indexes still drop).
# SKU is included on the variant table because catalogue search already
# matches variant SKUs; it is excluded from the relevance score in the
# view (a variant join would fan out). Statements are literals:
# index/table/column names cannot be bound as query parameters, and
# nothing here is user input.

from django.db import migrations

_CREATE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS products_name_trgm_idx "
    "ON products_products USING gin (name gin_trgm_ops);",
    "CREATE INDEX IF NOT EXISTS products_description_trgm_idx "
    "ON products_products USING gin (description gin_trgm_ops);",
    "CREATE INDEX IF NOT EXISTS products_category_trgm_idx "
    "ON products_products USING gin (category gin_trgm_ops);",
    "CREATE INDEX IF NOT EXISTS products_variant_sku_trgm_idx "
    "ON products_productvariant USING gin (sku gin_trgm_ops);",
)

_DROP_INDEXES = (
    "DROP INDEX IF EXISTS products_name_trgm_idx;",
    "DROP INDEX IF EXISTS products_description_trgm_idx;",
    "DROP INDEX IF EXISTS products_category_trgm_idx;",
    "DROP INDEX IF EXISTS products_variant_sku_trgm_idx;",
)


def _install_extension(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")


def _create_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in _CREATE_INDEXES:
        schema_editor.execute(statement)


def _drop_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in _DROP_INDEXES:
        schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0021_stockmovement_order"),
    ]

    operations = [
        migrations.RunPython(_install_extension, migrations.RunPython.noop),
        migrations.RunPython(_create_indexes, _drop_indexes),
    ]
