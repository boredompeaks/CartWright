from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase, tag

# task: T-20261120-003
# The last migration state before the additive variant train. Reversing to
# these targets proves the three new migrations are one reversible unit even
# though their FKs cross app boundaries.
BEFORE_VARIANT_TRAIN = [
    ("products", "0015_product_free_shipping"),
    ("cart", "0005_cart_user_owner"),
    ("orders", "0023_alter_order_user"),
]

ADDED_COLUMNS = {
    "products_productvariant": {
        "is_active",
        "position",
        "size_value",
        "size_unit",
    },
    "products_stockmovement": {"variant_id"},
    "products_stockreservation": {"variant_id"},
    "products_restocknotification": {"variant_id"},
    "cart_cartitem": {"variant_id"},
    "orders_orderitem": {"variant_id"},
}


@tag("migrations")
class VariantMigrationTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def _table_description(self, table):
        with connection.cursor() as cursor:
            return connection.introspection.get_table_description(cursor, table)

    def _columns(self, table):
        return {column.name for column in self._table_description(table)}

    def test_additive_migrations_apply_and_reverse(self):
        try:
            self._migrate(BEFORE_VARIANT_TRAIN)
            for table, added in ADDED_COLUMNS.items():
                self.assertTrue(
                    added.isdisjoint(self._columns(table)),
                    f"{table} carries {added} before the variant train",
                )
        finally:
            self._migrate(self._leaves())

        for table, added in ADDED_COLUMNS.items():
            columns = {column.name: column for column in self._table_description(table)}
            self.assertTrue(
                added.issubset(columns),
                f"{table} is missing {added - set(columns)}",
            )
            for name in added:
                if name.endswith("_id"):
                    self.assertTrue(
                        columns[name].null_ok,
                        f"{table}.{name} must stay nullable during the train",
                    )

    def test_cross_app_migrations_depend_on_the_products_leaf(self):
        # task: T-20261120-005 — parents from the loader graph, not from a
        # direct module import: the test then fails on the base tree with an
        # assertion (the node is absent) instead of an import error.
        graph = MigrationLoader(connection).graph
        for key in (
            ("cart", "0006_cartitem_variant"),
            ("orders", "0025_orderitem_variant"),
        ):
            self.assertIn(key, graph.nodes, f"{key} must exist at head")
            self.assertIn(
                ("products", "0016_variant_authority_fields"),
                graph.node_map[key].parents,
                f"{key[0]}.{key[1]} must run after the product variant fields",
            )

    def test_migration_states_pin_the_additive_field_contract(self):
        # task: T-20261120-005 — the migration files are the schema a deploy
        # applies; the live model cannot catch a migration-only default/null/
        # blank edit, so read each AddField state back from the executor.
        expectations = {
            ("products", "0016_variant_authority_fields"): (
                ("products", "ProductVariant", "is_active", {"default": True}),
                (
                    "products",
                    "ProductVariant",
                    "position",
                    {"default": 0, "blank": True},
                ),
                ("products", "ProductVariant", "size_unit", {"blank": True}),
                (
                    "products",
                    "ProductVariant",
                    "size_value",
                    {"null": True, "blank": True},
                ),
                ("products", "ProductVariant", "sku", {"blank": True}),
                (
                    "products",
                    "RestockNotification",
                    "variant",
                    {"null": True, "blank": True},
                ),
                (
                    "products",
                    "StockMovement",
                    "variant",
                    {"null": True, "blank": True},
                ),
                (
                    "products",
                    "StockReservation",
                    "variant",
                    {"null": True, "blank": True},
                ),
            ),
            ("cart", "0006_cartitem_variant"): (
                ("cart", "CartItem", "variant", {"null": True, "blank": True}),
            ),
            ("orders", "0025_orderitem_variant"): (
                ("orders", "OrderItem", "variant", {"null": True, "blank": True}),
            ),
        }
        graph = MigrationLoader(connection).graph
        for target in expectations:
            self.assertIn(target, graph.nodes, f"{target} must exist at head")
        try:
            for target, rows in expectations.items():
                MigrationExecutor(connection).migrate([target])
                apps = MigrationExecutor(connection).loader.project_state([target]).apps
                for app_label, model_name, field_name, attrs in rows:
                    field = apps.get_model(app_label, model_name)._meta.get_field(
                        field_name
                    )
                    for attr, expected in attrs.items():
                        self.assertEqual(
                            getattr(field, attr),
                            expected,
                            f"{target[0]}.{target[1]}: "
                            f"{model_name}.{field_name}.{attr}",
                        )
        finally:
            self._migrate(self._leaves())
