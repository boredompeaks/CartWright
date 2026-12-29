import importlib
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase, tag
from rest_framework.test import APIClient

from products.models import Product as LiveProduct
from products.models import ProductVariant as LiveVariant
from products.serializers import ProductSerializer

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


# task: #121 — 0019 backfills one sole active variant for every product with
# ZERO variant rows (the serializer legacy shape), mirroring legacy
# price/stock explicitly; products that already have rows (even inactive
# ones) are untouched.
PRE_BACKFILL = ("products", "0018_products_safety_stock")
BACKFILL = ("products", "0019_backfill_default_variants")


@tag("migrations")
class VariantBackfillMigrationTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def _assert_backfill_node(self):
        graph = MigrationLoader(connection).graph
        self.assertIn(BACKFILL, graph.nodes, f"{BACKFILL} must exist at head")
        self.assertIn(
            PRE_BACKFILL,
            graph.node_map[BACKFILL].parents,
            "0019 must run immediately after 0018",
        )

    def _seed_pre_backfill(self):
        self._migrate([PRE_BACKFILL])
        apps = MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
        product_model = apps.get_model("products", "products")
        variant_model = apps.get_model("products", "ProductVariant")

        def make(name, slug, price, stock, is_active=True):
            return product_model.objects.create(
                name=name,
                slug=slug,
                description=f"{name} description",
                price=Decimal(price),
                size=50,
                stock=stock,
                category="cartwright",
                is_active=is_active,
            )

        legacy = make("Legacy Aura", "legacy-aura", "499.00", 7)
        dormant = make("Dormant Aura", "dormant-aura", "299.00", 3, is_active=False)
        slugless = make("Slugless Balm", None, "129.00", 2)
        collision = make("Collision Aura", "collision-aura", "59.00", 1)
        donor = make("Donor Aura", "donor-aura", "10.00", 1)
        variant_model.objects.create(
            product=donor,
            name="Existing",
            sku="collision-aura-default",
            price=Decimal("10.00"),
            stock=1,
            is_active=True,
        )
        # Second collision forces the suffix walk past "-2" to "-3".
        donor_two = make("Donor Two Aura", "donor-two-aura", "20.00", 1)
        variant_model.objects.create(
            product=donor_two,
            name="Existing Two",
            sku="collision-aura-default-2",
            price=Decimal("20.00"),
            stock=1,
            is_active=True,
        )
        # Long base: first candidate truncates to 64 chars and is taken, so
        # the retry must truncate the base again before appending "-2".
        long_slug = "a" * 70
        long_product = make("Long Aura", long_slug, "79.00", 6)
        donor_three = make("Donor Three Aura", "donor-three-aura", "30.00", 1)
        variant_model.objects.create(
            product=donor_three,
            name="Existing Three",
            sku="a" * 64,
            price=Decimal("30.00"),
            stock=1,
            is_active=True,
        )
        faded = make("Faded Aura", "faded-aura", "888.00", 5)
        variant_model.objects.create(
            product=faded,
            name="Faded",
            sku="faded-aura-faded",
            price=Decimal("777.00"),
            stock=4,
            is_active=False,
        )
        duo = make("Duo Aura", "duo-aura", "200.00", 9)
        variant_model.objects.create(
            product=duo,
            name="One",
            sku="duo-aura-one",
            price=Decimal("150.00"),
            stock=2,
            is_active=True,
        )
        variant_model.objects.create(
            product=duo,
            name="Two",
            sku="duo-aura-two",
            price=Decimal("200.00"),
            stock=7,
            is_active=True,
        )
        return {
            "legacy": legacy.pk,
            "dormant": dormant.pk,
            "slugless": slugless.pk,
            "collision": collision.pk,
            "donor": donor.pk,
            "donor_two": donor_two.pk,
            "long": long_product.pk,
            "donor_three": donor_three.pk,
            "faded": faded.pk,
            "duo": duo.pk,
        }

    # Live-model reads while the DB sits at a historical state must defer
    # weight_grams (added by products/0023, after the backfill state),
    # restock_cycle (products/0024, #241), the catalogue aggregates
    # (products/0026, #354), the tax keys (products/0029) and the cutover
    # image columns (products/0030/0032): a plain get() would SELECT a column
    # the historical schema does not have.
    _LIVE_VARIANT_DEFER = (
        "weight_grams",
        "tax_code",
        "hsn_code",
        "image",
        "legacy_image",
    )

    def _live_product(self, **lookup):
        from django.db.models import Prefetch

        return (
            LiveProduct.objects.defer(
                "weight_grams",
                "restock_cycle",
                "has_variants",
                "has_active_variants",
                "variant_min_price",
                "tax_code",
                "hsn_code",
            )
            .prefetch_related(
                Prefetch(
                    "variants",
                    queryset=LiveVariant.objects.defer(*self._LIVE_VARIANT_DEFER),
                )
            )
            .get(**lookup)
        )

    @staticmethod
    def _legacy_display(target, slug):
        apps = MigrationExecutor(connection).loader.project_state([target]).apps
        product_model = apps.get_model("products", "products")
        row = product_model.objects.get(slug=slug)
        return (f"{row.price:.2f}", row.stock, row.stock > 0)

    def _displayed(self, slug):
        # The getters alone: the full payload reads tables this state lacks.
        serializer, product = ProductSerializer(), self._live_product(slug=slug)
        return (
            serializer.get_price(product),
            serializer.get_stock(product),
            serializer.get_in_stock(product),
        )

    def _sole(self, slug):
        variants = list(self._live_product(slug=slug).variants.all())
        self.assertEqual(len(variants), 1, f"{slug} must have exactly one variant")
        return variants[0]

    def test_backfill_creates_sole_variant_and_preserves_displayed_payload(self):
        self._assert_backfill_node()
        try:
            ids = self._seed_pre_backfill()
            zero_ids = [
                ids[key]
                for key in ("legacy", "dormant", "slugless", "collision", "long")
            ]
            # Preflight: a duplicate case-insensitive name is impossible for a
            # zero-row product — pin that premise rather than assuming it.
            self.assertEqual(
                LiveVariant.objects.filter(product_id__in=zero_ids).count(), 0
            )
            pre = {
                slug: self._legacy_display(PRE_BACKFILL, slug)
                for slug in ("legacy-aura", "dormant-aura", "collision-aura")
            }
            self.assertEqual(pre["legacy-aura"], ("499.00", 7, True))
            self.assertEqual(pre["dormant-aura"], ("299.00", 3, True))
            self.assertEqual(pre["collision-aura"], ("59.00", 1, True))

            self._migrate([BACKFILL])

            # Every zero-variant product gains exactly one active sole variant
            # mirroring legacy price (explicit, never NULL) and stock.
            legacy = self._sole("legacy-aura")
            self.assertEqual(legacy.name, "Default")
            self.assertEqual(legacy.sku, "legacy-aura-default")
            self.assertEqual(legacy.price, Decimal("499.00"))
            self.assertEqual(legacy.stock, 7)
            self.assertTrue(legacy.is_active)
            self.assertEqual(legacy.position, 0)

            dormant = self._sole("dormant-aura")
            self.assertEqual(dormant.sku, "dormant-aura-default")
            self.assertEqual(dormant.price, Decimal("299.00"))
            self.assertEqual(dormant.stock, 3)
            self.assertTrue(dormant.is_active)

            slugless_variants = list(
                self._live_product(pk=ids["slugless"]).variants.all()
            )
            self.assertEqual(len(slugless_variants), 1)
            self.assertEqual(
                slugless_variants[0].sku, f"product-{ids['slugless']}-default"
            )
            self.assertEqual(slugless_variants[0].price, Decimal("129.00"))
            self.assertEqual(slugless_variants[0].stock, 2)
            self.assertTrue(slugless_variants[0].is_active)

            # Blank-SKU collisions with both donors retry past "-2" to "-3".
            collision = self._sole("collision-aura")
            self.assertEqual(collision.sku, "collision-aura-default-3")
            self.assertEqual(collision.price, Decimal("59.00"))
            self.assertEqual(collision.stock, 1)
            self.assertTrue(collision.is_active)

            long_variant = self._sole("a" * 70)
            self.assertEqual(long_variant.sku, "a" * 62 + "-2")
            self.assertEqual(len(long_variant.sku), 64)
            self.assertEqual(long_variant.price, Decimal("79.00"))
            self.assertEqual(long_variant.stock, 6)
            self.assertTrue(long_variant.is_active)

            # Products that already had rows — even inactive-only — untouched.
            self.assertEqual(
                [
                    (v.name, v.sku, v.price, v.stock, v.is_active)
                    for v in self._live_product(pk=ids["donor"]).variants.all()
                ],
                [("Existing", "collision-aura-default", Decimal("10.00"), 1, True)],
            )
            self.assertEqual(
                [
                    (v.name, v.sku, v.price, v.stock, v.is_active)
                    for v in self._live_product(pk=ids["faded"]).variants.all()
                ],
                [("Faded", "faded-aura-faded", Decimal("777.00"), 4, False)],
            )
            self.assertEqual(
                [
                    (v.name, v.sku, v.stock)
                    for v in self._live_product(pk=ids["duo"])
                    .variants.all()
                    .order_by("id")
                ],
                [("One", "duo-aura-one", 2), ("Two", "duo-aura-two", 7)],
            )
            self.assertEqual(LiveVariant.objects.count(), 11)

            # The live serializer reads the head schema (0032 included), so
            # migrate to head before reading the displayed payload; the
            # migration rows created at 0019 stay the same.
            self._migrate(self._leaves())

            # Displayed price (min active variant) / stock (sum) identical.
            post = {
                slug: self._displayed(slug)
                for slug in ("legacy-aura", "dormant-aura", "collision-aura")
            }
            self.assertEqual(post, pre)
            self.assertEqual(self._displayed("duo-aura"), ("150.00", 9, True))
            self.assertEqual(self._displayed("faded-aura"), (None, 0, False))

            # The inactive product gains its variant but stays hidden.
            # The API reads live models, so run it at head schema.
            client = APIClient()
            self.assertEqual(
                client.get("/api/v1/store/products/legacy-aura/").status_code, 200
            )
            self.assertEqual(
                client.get("/api/v1/store/products/dormant-aura/").status_code, 404
            )
            listed = client.get("/api/v1/store/products/", {"search": "Aura"}).data[
                "results"
            ]
            listed_slugs = [row["slug"] for row in listed]
            self.assertIn("legacy-aura", listed_slugs)
            self.assertNotIn("dormant-aura", listed_slugs)
        finally:
            self._migrate(self._leaves())

    def test_backfill_locks_product_row_and_copies_reread_values(self):
        # Row-lock SHAPE pin (the test_postgres_row_locking idiom): the
        # backfill must ask for select_for_update on the product row and copy
        # price/stock re-read under that lock, so a payment or staff PATCH
        # committing during deployment cannot leave stale copied values.
        from unittest import mock

        from django.db.models import QuerySet
        from django.test.utils import CaptureQueriesContext

        self._assert_backfill_node()
        try:
            ids = self._seed_pre_backfill()
            # A writer commits after seeding: the copy must see these values.
            LiveProduct.objects.filter(pk=ids["legacy"]).update(
                price=Decimal("450.00"), stock=6
            )
            module = importlib.import_module(
                "products.migrations.0019_backfill_default_variants"
            )
            apps = (
                MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
            )
            locked = set()
            original = QuerySet.select_for_update

            def spy(queryset, *args, **kwargs):
                # Record no_key too: SQLite drops the lock SQL, so the kwarg
                # is the only engine-independent evidence of the lock shape.
                locked.add(
                    (queryset.model._meta.label_lower, kwargs.get("no_key", False))
                )
                return original(queryset, *args, **kwargs)

            with (
                mock.patch.object(QuerySet, "select_for_update", spy),
                CaptureQueriesContext(connection) as captured,
            ):
                module.backfill_default_variants(
                    apps, SimpleNamespace(connection=connection)
                )
            # task: #121 — preliminary NO KEY plus decisive plain FOR UPDATE.
            self.assertIn(("products.products", True), locked)
            self.assertIn(("products.products", False), locked)
            if connection.features.has_select_for_update:
                lock_sql = [
                    q["sql"].upper()
                    for q in captured.captured_queries
                    if 'FROM "products_products"' in q["sql"]
                    and (
                        "FOR UPDATE" in q["sql"].upper()
                        or "FOR NO KEY UPDATE" in q["sql"].upper()
                    )
                ]
                self.assertTrue(
                    any("FOR NO KEY UPDATE" in sql for sql in lock_sql),
                    f"backfill issued no preliminary product row lock: {lock_sql[:3]}",
                )
                self.assertTrue(
                    any("FOR NO KEY UPDATE" not in sql for sql in lock_sql),
                    "backfill issued no plain FOR UPDATE product row lock",
                )
            variant = self._sole("legacy-aura")
            self.assertEqual(variant.price, Decimal("450.00"))
            self.assertEqual(variant.stock, 6)
        finally:
            self._migrate(self._leaves())

    def test_backfill_rerun_reverse_and_reapply_are_idempotent(self):
        self._assert_backfill_node()
        try:
            self._seed_pre_backfill()
            self._migrate([BACKFILL])
            self.assertEqual(LiveVariant.objects.count(), 11)
            skus_before = sorted(LiveVariant.objects.values_list("sku", flat=True))

            # Direct forward rerun: the zero-variant guard creates nothing.
            module = importlib.import_module(
                "products.migrations.0019_backfill_default_variants"
            )
            apps = MigrationExecutor(connection).loader.project_state([BACKFILL]).apps
            module.backfill_default_variants(
                apps, SimpleNamespace(connection=connection)
            )
            self.assertEqual(LiveVariant.objects.count(), 11)

            # Reverse is a documented no-op: rows (possibly staff-edited
            # since) survive; reapplying still creates nothing new.
            self._migrate([PRE_BACKFILL])
            self.assertEqual(LiveVariant.objects.count(), 11)
            self._migrate([BACKFILL])
            self.assertEqual(LiveVariant.objects.count(), 11)
            self.assertEqual(
                sorted(LiveVariant.objects.values_list("sku", flat=True)), skus_before
            )
        finally:
            self._migrate(self._leaves())

    # task: #121 — locks must release between batches while the (non-atomic)
    # migration is still running later batches. PG-only: SQLite has no row
    # locks, so the probe degrades to a skip there.
    def test_backfill_releases_locks_between_batches(self):
        if not connection.features.has_select_for_update:
            self.skipTest("PG row locks required: SQLite cannot prove release")
        module = importlib.import_module(
            "products.migrations.0019_backfill_default_variants"
        )
        batch_size = getattr(module, "_BATCH_SIZE", 500)
        total = batch_size + 2
        paused = threading.Event()
        release = threading.Event()
        result = {}
        original_sku = module._sku_candidates
        calls = {"n": 0}

        def gated(*args, **kwargs):
            calls["n"] += 1
            n = calls["n"]
            gen = original_sku(*args, **kwargs)
            first = next(gen)
            if n == batch_size + 1:
                paused.set()
                if not release.wait(15):
                    raise RuntimeError("batch gate timeout")

            def wrapped():
                yield first
                yield from gen

            return wrapped()

        def run_migration():
            try:
                MigrationExecutor(connections["default"]).migrate([BACKFILL])
                result["a"] = "ok"
            except Exception as exc:
                result["a"] = f"{type(exc).__name__}: {exc}"
            finally:
                connections["default"].close()

        try:
            self._assert_backfill_node()
            self._migrate([PRE_BACKFILL])
            apps = (
                MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
            )
            product_model = apps.get_model("products", "products")
            product_model.objects.bulk_create(
                [
                    product_model(
                        name=f"Batch {i}",
                        slug=f"batch-{i}",
                        description="d",
                        price=Decimal("1.00"),
                        size=1,
                        stock=1,
                        category="cartwright",
                    )
                    for i in range(total)
                ]
            )
            first_pk = (
                LiveProduct.objects.order_by("id").values_list("pk", flat=True).first()
            )

            def update_first():
                try:
                    with transaction.atomic(using="default"):
                        with connections["default"].cursor() as cur:
                            cur.execute("SET LOCAL lock_timeout = '3s'")
                        with connections["default"].cursor() as cur:
                            cur.execute(
                                "UPDATE products_products "
                                "SET price = price + 1 WHERE id = %s",
                                [first_pk],
                            )
                    result["b"] = "updated"
                except Exception as exc:
                    result["b"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            module._sku_candidates = gated
            worker = threading.Thread(target=run_migration, name="pr160-migrate")
            worker.start()
            self.assertTrue(paused.wait(15), "migration never reached batch 2")
            updater = threading.Thread(target=update_first, name="pr160-update")
            updater.start()
            updater.join(10)
            self.assertEqual(result.get("b"), "updated")
            release.set()
            worker.join(15)
            self.assertEqual(result.get("a"), "ok")
            self.assertEqual(LiveVariant.objects.count(), total)
        finally:
            release.set()
            module._sku_candidates = original_sku
            self._migrate(self._leaves())

    # task: #121 — a staff variant committed after the preliminary exists
    # check must be seen by the decisive re-check: no unwanted Default.
    def test_backfill_skips_product_when_staff_variant_lands_after_check(self):
        if not connection.features.has_select_for_update:
            self.skipTest("PG row locks required: SQLite cannot prove serialization")
        from django.db.models import QuerySet

        module = importlib.import_module(
            "products.migrations.0019_backfill_default_variants"
        )
        checked = threading.Event()
        release = threading.Event()
        result = {}
        state = {"paused": False}
        original_exists = QuerySet.exists
        try:
            self._assert_backfill_node()
            ids = self._seed_pre_backfill()
            apps = MigrationExecutor(connection).loader.project_state([BACKFILL]).apps
            variant_model = apps.get_model("products", "ProductVariant")

            def spy_exists(queryset):
                outcome = original_exists(queryset)
                if (
                    threading.current_thread().name == "pr160-backfill"
                    and queryset.model is variant_model
                    and not state["paused"]
                ):
                    state["paused"] = True
                    checked.set()
                    if not release.wait(15):
                        raise RuntimeError("exists gate timeout")
                return outcome

            def run_backfill():
                try:
                    module.backfill_default_variants(
                        apps, SimpleNamespace(connection=connections["default"])
                    )
                    result["a"] = "ok"
                except Exception as exc:
                    result["a"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            QuerySet.exists = spy_exists
            worker = threading.Thread(target=run_backfill, name="pr160-backfill")
            worker.start()
            self.assertTrue(checked.wait(15), "backfill never ran its exists check")
            # Historical insert: the DB sits at the backfill state, where the
            # live variant model's weight_grams column does not exist yet.
            variant_model.objects.create(
                product_id=ids["legacy"],
                name="Staff",
                sku="legacy-aura-staff",
                price=Decimal("450.00"),
                stock=6,
                is_active=True,
            )
            release.set()
            worker.join(15)
            self.assertEqual(result.get("a"), "ok")
            names = [
                v.name
                for v in LiveVariant.objects.defer(*self._LIVE_VARIANT_DEFER).filter(
                    product_id=ids["legacy"]
                )
            ]
            self.assertEqual(names, ["Staff"])
            self.assertEqual(self._sole("dormant-aura").name, "Default")
        finally:
            QuerySet.exists = original_exists
            release.set()
            self._migrate(self._leaves())

    # task: #121 — a product deleted after the snapshot but before its lock
    # is skipped; the rest of the migration still completes.
    def test_backfill_skips_product_deleted_after_snapshot(self):
        from unittest import mock

        from django.db.models import QuerySet

        module = importlib.import_module(
            "products.migrations.0019_backfill_default_variants"
        )
        self._assert_backfill_node()
        try:
            ids = self._seed_pre_backfill()
            apps = (
                MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
            )
            product_model = apps.get_model("products", "products")
            original = QuerySet.select_for_update
            state = {"deleted": False}

            def spy(queryset, *args, **kwargs):
                if not state["deleted"] and queryset.model is product_model:
                    state["deleted"] = True
                    # Historical delete: the DB sits at 0018, where the live
                    # StockMovement.order column (0021) does not exist yet and
                    # the live collector would select it.
                    product_model.objects.filter(pk=ids["legacy"]).delete()
                return original(queryset, *args, **kwargs)

            error = None
            with mock.patch.object(QuerySet, "select_for_update", spy):
                try:
                    module.backfill_default_variants(
                        apps, SimpleNamespace(connection=connection)
                    )
                except Exception as exc:
                    error = exc
            self.assertIsNone(error)
            self.assertFalse(LiveProduct.objects.filter(pk=ids["legacy"]).exists())
            self.assertEqual(self._sole("dormant-aura").name, "Default")
        finally:
            self._migrate(self._leaves())

    # task: #121 — poll lock state (not fixed sleeps) until a peer is visibly
    # blocked, so the deadlock cycle is formed deterministically.
    def _wait_until_lock_blocked(self, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with connection.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
                if cur.fetchone()[0]:
                    return True
            time.sleep(0.005)
        return False

    # task: #121 — cart merge inserting high-then-low must not deadlock with
    # the backfill: per-product locks mean the backfill never waits on high
    # while holding low, and lock_timeout defers the contended product.
    def test_backfill_cart_merge_reverse_order_no_deadlock(self):
        if not connection.features.has_select_for_update:
            self.skipTest("PG row locks required: SQLite cannot prove serialization")
        from cart.models import Cart, CartItem

        module = importlib.import_module(
            "products.migrations.0019_backfill_default_variants"
        )
        try:
            self._migrate([PRE_BACKFILL])
            apps = (
                MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
            )
            product_model = apps.get_model("products", "products")
            variant_model = apps.get_model("products", "ProductVariant")
            low = product_model.objects.create(
                name="Rev Low",
                slug="rev-low",
                description="d",
                price=Decimal("3.00"),
                size=1,
                stock=3,
                category="cartwright",
            )
            high = product_model.objects.create(
                name="Rev High",
                slug="rev-high",
                description="d",
                price=Decimal("4.00"),
                size=1,
                stock=4,
                category="cartwright",
            )
            self.assertLess(low.pk, high.pk)
            source = Cart.objects.create(session_id="rev-src")
            target = Cart.objects.create(session_id="rev-dst")
            paused, release_backfill = threading.Event(), threading.Event()
            merge_ready, merge_go = threading.Event(), threading.Event()
            result = {}
            original_save = variant_model.save
            state = {"n": 0}

            def spy_save(instance, *args, **kwargs):
                state["n"] += 1
                if state["n"] == 1:
                    paused.set()
                    if not release_backfill.wait(20):
                        raise RuntimeError("save gate timeout")
                return original_save(instance, *args, **kwargs)

            def merge():
                try:
                    with transaction.atomic(using="default"):
                        list(
                            Cart.objects.select_for_update()
                            .filter(pk__in=[source.pk, target.pk])
                            .order_by("pk")
                        )
                        CartItem.objects.using("default").create(
                            cart_id=target.pk, product_id=high.pk, quantity=1
                        )
                        CartItem.objects.using("default").create(
                            cart_id=target.pk, product_id=low.pk, quantity=1
                        )
                        merge_ready.set()
                        if not merge_go.wait(20):
                            raise RuntimeError("merge go timeout")
                    result["m"] = "ok"
                except Exception as exc:
                    result["m"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            def backfill():
                try:
                    module.backfill_default_variants(
                        apps, SimpleNamespace(connection=connections["default"])
                    )
                    result["a"] = "ok"
                except Exception as exc:
                    result["a"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            variant_model.save = spy_save
            merger = threading.Thread(target=merge, name="delta2-merge")
            worker = threading.Thread(target=backfill, name="delta2-backfill")
            try:
                merger.start()
                self.assertTrue(merge_ready.wait(15), "merge never became ready")
                worker.start()
                self.assertTrue(paused.wait(15), "backfill never reached insert")
                merge_go.set()
                merge_blocked = self._wait_until_lock_blocked()
                release_backfill.set()
                worker.join(30)
                merger.join(30)
            finally:
                release_backfill.set()
                merge_go.set()
                variant_model.save = original_save
            print(f"PROBE delta2 cart-reverse result={result} blocked={merge_blocked}")
            self.assertTrue(merge_blocked, "merge commit never blocked on low")
            self.assertEqual(result.get("a"), "ok")
            self.assertEqual(result.get("m"), "ok")
            for product in (low, high):
                variants = list(
                    LiveVariant.objects.defer(*self._LIVE_VARIANT_DEFER).filter(
                        product_id=product.pk
                    )
                )
                self.assertEqual(len(variants), 1, "Default exactly once")
                self.assertEqual(variants[0].name, "Default")
            items = CartItem.objects.filter(cart_id=target.pk).order_by("product_id")
            self.assertEqual(
                [(item.product_id, item.quantity) for item in items],
                [(low.pk, 1), (high.pk, 1)],
            )
        finally:
            self._migrate(self._leaves())

    # task: #121 — an uncommitted staff variant carrying the backfill's SKU
    # must not deadlock the migration: the insert wait times out, the product
    # defers, and the next pass sees the committed staff row (no Default).
    def test_backfill_staff_same_sku_insert_no_deadlock(self):
        if not connection.features.has_select_for_update:
            self.skipTest("PG row locks required: SQLite cannot prove serialization")
        module = importlib.import_module(
            "products.migrations.0019_backfill_default_variants"
        )
        try:
            self._migrate([PRE_BACKFILL])
            apps = (
                MigrationExecutor(connection).loader.project_state([PRE_BACKFILL]).apps
            )
            product_model = apps.get_model("products", "products")
            variant_model = apps.get_model("products", "ProductVariant")
            product = product_model.objects.create(
                name="Race D",
                slug="race-d",
                description="d",
                price=Decimal("5.00"),
                size=1,
                stock=5,
                category="cartwright",
            )
            staff_inserted, staff_go = threading.Event(), threading.Event()
            paused, release_backfill = threading.Event(), threading.Event()
            result = {}
            original_save = variant_model.save
            state = {"gated": False}

            def spy_save(instance, *args, **kwargs):
                if (
                    threading.current_thread().name == "delta2-sku-backfill"
                    and not state["gated"]
                ):
                    state["gated"] = True
                    paused.set()
                    if not release_backfill.wait(20):
                        raise RuntimeError("save gate timeout")
                return original_save(instance, *args, **kwargs)

            def staff():
                try:
                    with transaction.atomic(using="default"):
                        variant_model.objects.using("default").create(
                            product_id=product.pk,
                            name="Default",
                            sku="race-d-default",
                            price=Decimal("9.00"),
                            stock=5,
                            is_active=True,
                        )
                        staff_inserted.set()
                        if not staff_go.wait(20):
                            raise RuntimeError("staff go timeout")
                    result["s"] = "ok"
                except Exception as exc:
                    result["s"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            def backfill():
                try:
                    module.backfill_default_variants(
                        apps, SimpleNamespace(connection=connections["default"])
                    )
                    result["a"] = "ok"
                except Exception as exc:
                    result["a"] = f"{type(exc).__name__}: {exc}"
                finally:
                    connections["default"].close()

            variant_model.save = spy_save
            staffer = threading.Thread(target=staff, name="delta2-sku-staff")
            worker = threading.Thread(target=backfill, name="delta2-sku-backfill")
            try:
                staffer.start()
                self.assertTrue(staff_inserted.wait(15), "staff never inserted")
                worker.start()
                self.assertTrue(paused.wait(15), "backfill never reached insert")
                staff_go.set()
                staff_blocked = self._wait_until_lock_blocked()
                release_backfill.set()
                worker.join(30)
                staffer.join(30)
            finally:
                release_backfill.set()
                staff_go.set()
                variant_model.save = original_save
            print(f"PROBE delta2 staff-sku result={result} blocked={staff_blocked}")
            self.assertTrue(staff_blocked, "staff commit never blocked on product")
            self.assertEqual(result.get("a"), "ok")
            # Lock timeout (500ms) yields before deadlock detection (1s):
            # staff commits, the deferred pass sees it, no second Default.
            self.assertEqual(result.get("s"), "ok")
            variants = list(
                LiveVariant.objects.defer(*self._LIVE_VARIANT_DEFER).filter(
                    product_id=product.pk
                )
            )
            self.assertEqual(len(variants), 1, "exactly one variant survives")
            self.assertEqual(variants[0].price, Decimal("9.00"))
        finally:
            self._migrate(self._leaves())
