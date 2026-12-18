"""Migration pins for the #354 aggregate backfill: forward, reverse, rerun."""

from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

BEFORE = [
    ("products", "0026_product_has_active_variants_product_has_variants_and_more")
]
AFTER = [("products", "0027_backfill_variant_aggregates")]
BELOW_SCHEMA = [("products", "0025_rename_products_product")]


def _project_apps(targets):
    return MigrationExecutor(connection).loader.project_state(targets).apps


@tag("migrations")
class VariantAggregateBackfillMigrationTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _columns(self, table):
        with connection.cursor() as cursor:
            return {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, table
                )
            }

    def test_forward_reverse_and_rerun(self):
        try:
            self._migrate(BEFORE)
            apps = _project_apps(BEFORE)
            Product = apps.get_model("products", "Product")
            Variant = apps.get_model("products", "ProductVariant")
            with_variants = Product.objects.create(
                name="Backfill Rose",
                slug="backfill-rose",
                description="d",
                price=Decimal("99.00"),
                size=50,
                stock=0,
                category="Floral",
            )
            Variant.objects.create(
                product=with_variants,
                name="Active",
                sku="mig-active",
                price=Decimal("20.00"),
                stock=1,
                is_active=True,
            )
            Variant.objects.create(
                product=with_variants,
                name="Retired",
                sku="mig-retired",
                price=Decimal("5.00"),
                stock=0,
                is_active=False,
            )
            legacy = Product.objects.create(
                name="Backfill Legacy",
                slug="backfill-legacy",
                description="d",
                price=Decimal("12.34"),
                size=50,
                stock=3,
                category="Floral",
            )

            self._migrate(AFTER)
            Product = _project_apps(AFTER).get_model("products", "Product")
            row = Product.objects.get(pk=with_variants.pk)
            # The retired 5.00 must not win the minimum.
            self.assertEqual(
                (row.has_variants, row.has_active_variants, row.variant_min_price),
                (True, True, Decimal("20.00")),
            )
            legacy_row = Product.objects.get(pk=legacy.pk)
            self.assertEqual(
                (
                    legacy_row.has_variants,
                    legacy_row.has_active_variants,
                    legacy_row.variant_min_price,
                ),
                (False, False, None),
            )

            self._migrate(BELOW_SCHEMA)
            self.assertNotIn("has_variants", self._columns("products_products"))

            Variant = _project_apps(BELOW_SCHEMA).get_model(
                "products", "ProductVariant"
            )
            Variant.objects.filter(sku="mig-active").update(price=Decimal("7.00"))

            self._migrate(AFTER)
            Product = _project_apps(AFTER).get_model("products", "Product")
            row = Product.objects.get(pk=with_variants.pk)
            self.assertEqual(row.variant_min_price, Decimal("7.00"))
            self.assertTrue(row.has_active_variants)
        finally:
            self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
