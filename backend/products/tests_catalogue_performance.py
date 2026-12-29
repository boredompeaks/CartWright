"""Catalogue read-model pins (#354).

The public list/search must read variant-derived state from the Product
columns, never re-aggregate the variant table per request; and those columns
must stay exact under every mutation path. The base commit issues 7 full
variant scans per list page (report: 13,354 seq scans / 267M tuples over the
bench run); the SQL-shape pin below fails on it.
"""

import io
import json
import os
import random
import tempfile
import threading
import time
from decimal import Decimal
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import close_old_connections, connection, transaction
from django.test import RequestFactory, TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext

from common.testing import ApiTestCase
from products.models import (
    Product,
    ProductVariant,
    ProductVariantQuerySet,
    _aggregate_chunks,
    lock_catalogue_aggregates,
)
from products.views import _catalogue_queryset


def _expected_aggregates(product):
    rows = list(product.variants.all())
    prices = [row.price for row in rows if row.is_active and row.price is not None]
    return {
        "has_variants": bool(rows),
        "has_active_variants": any(row.is_active for row in rows),
        "variant_min_price": min(prices) if prices else None,
    }


def _aggregate_snapshot(product_id):
    """Stored columns and the live aggregate from one statement (one snapshot).

    Comparing two statements could read a commit in between and call a
    consistent pair stale; a single row subquery cannot.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.has_variants, p.has_active_variants, p.variant_min_price,
                   (SELECT COUNT(*) FROM products_productvariant v
                     WHERE v.product_id = p.id),
                   (SELECT COUNT(*) FROM products_productvariant v
                     WHERE v.product_id = p.id AND v.is_active),
                   (SELECT MIN(v.price) FROM products_productvariant v
                     WHERE v.product_id = p.id AND v.is_active)
              FROM products_products p WHERE p.id = %s
            """,
            [product_id],
        )
        stored_any, stored_active, stored_min, live_any, live_active, live_min = (
            cursor.fetchone()
        )
    return {
        "has_variants": (stored_any, live_any > 0),
        "has_active_variants": (stored_active, live_active > 0),
        "variant_min_price": (stored_min, live_min),
    }


@tag("products")
class CatalogueQueryShapeTests(ApiTestCase):
    def setUp(self):
        for index in range(5):
            product = self.make_product(name=f"Catalogue Rose {index}", price="10.00")
            self.make_variant(product=product, name="Large", price="12.00")

    def _capture(self, params=None):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get("/api/v1/store/products/", params or {})
        self.assertEqual(response.status_code, 200, response.data)
        return captured, response

    def _variant_queries(self, captured):
        return [
            query["sql"]
            for query in captured.captured_queries
            if "products_productvariant" in query["sql"]
        ]

    def test_list_is_a_constant_four_queries_with_one_variant_query(self):
        captured, _response = self._capture()
        # Count, page, and one prefetch each for variants and gallery images.
        self.assertEqual(len(captured.captured_queries), 4)
        # Only the page's prefetch touches variants; count and page read the
        # Product columns. On the base shape both of those join variants.
        self.assertEqual(len(self._variant_queries(captured)), 1)
        self.assertNotIn("GROUP BY", captured.captured_queries[1]["sql"])

    def test_search_is_a_constant_query_count_without_a_variant_group_by(self):
        captured, _response = self._capture({"search": "catalogue rose"})
        # PostgreSQL first checks whether to fall back to the word match.
        expected = 5 if connection.vendor == "postgresql" else 4
        self.assertEqual(len(captured.captured_queries), expected)
        # SKU search legitimately probes variants; the MIN/join aggregate that
        # blew the page up must not come back.
        for query in captured.captured_queries:
            self.assertNotIn("GROUP BY", query["sql"])


@tag("products")
class CatalogueAggregateInvariantTests(ApiTestCase):
    def _assert_exact(self, product):
        product.refresh_from_db()
        self.assertEqual(
            {
                "has_variants": product.has_variants,
                "has_active_variants": product.has_active_variants,
                "variant_min_price": product.variant_min_price,
            },
            _expected_aggregates(product),
        )
        row = _catalogue_queryset().filter(pk=product.pk).values("from_price").first()
        expected_price = (
            product.price if not product.has_variants else product.variant_min_price
        )
        if row is not None:
            self.assertEqual(row["from_price"], expected_price)

    def test_random_mutations_keep_aggregates_exact(self):
        rng = random.Random(20261218)
        product = self.make_product(name="Mutating Rose", price="50.00")
        self._assert_exact(product)

        for step in range(30):
            variants = list(product.variants.all())
            action = rng.choice(
                ["create", "price", "flip", "delete"]
                if len(variants) > 1
                else ["create", "price", "flip"]
            )
            if action == "create":
                ProductVariant.objects.create(
                    product=product,
                    name=f"Step {step}",
                    price=rng.choice([None, Decimal("9.99"), Decimal("120.00")]),
                    is_active=rng.choice([True, False]),
                    stock=1,
                )
            elif action == "price":
                variant = rng.choice(variants)
                variant.price = rng.choice([None, Decimal("1.00"), Decimal("75.50")])
                variant.save(update_fields=["price"])
            elif action == "flip":
                variant = rng.choice(variants)
                variant.is_active = not variant.is_active
                variant.save(update_fields=["is_active"])
            else:
                rng.choice(variants).delete()
            self._assert_exact(product)

        # Draining to zero is the legacy boundary: has_variants must fall back
        # to the product column, not stay true from a stale row.
        for variant in list(product.variants.all()):
            variant.delete()
            self._assert_exact(product)

        # The public payload is the variant-derived display, not the columns.
        response = self.client.get("/api/v1/store/products/")
        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        expected = _expected_aggregates(product)
        row = next(
            (item for item in response.data["results"] if item["id"] == product.pk),
            None,
        )
        if expected["has_variants"] and not expected["has_active_variants"]:
            self.assertIsNone(row, "a product with no active variant was listed")
            return
        self.assertIsNotNone(row)
        if not expected["has_variants"]:
            self.assertEqual(row["price"], f"{product.price:f}")
        elif expected["variant_min_price"] is None:
            self.assertIsNone(row["price"])
        else:
            self.assertEqual(row["price"], f"{expected['variant_min_price']:f}")

    def test_legacy_product_without_variants_still_lists_at_its_own_price(self):
        product = Product.objects.create(
            name="Legacy Musk",
            description="No variant rows.",
            price=Decimal("12.34"),
            size=50,
            stock=7,
            category="Floral",
        )
        self._assert_exact(product)
        response = self.client.get("/api/v1/store/products/")
        row = next(
            item for item in response.data["results"] if item["id"] == product.pk
        )
        self.assertEqual(row["price"], "12.34")


@tag("products", "e2e")
class CatalogueAggregateConcurrencyTests(TransactionTestCase):
    """Readers never observe a stored aggregate that disagrees with the rows.

    Two writers mutate one product at once (price change and is_active flip)
    while a reader compares the stored columns with the live aggregate in one
    statement, so each check is a single snapshot. Writers refresh under the
    product row lock; without it a recompute can commit an older minimum.
    """

    def setUp(self):
        self.product = Product.objects.create(
            name="Contended Aggregate Rose",
            description="Two writers, one read model.",
            price=Decimal("100.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        self.left = ProductVariant.objects.create(
            product=self.product, name="Left", price=Decimal("10.00"), stock=1
        )
        self.right = ProductVariant.objects.create(
            product=self.product, name="Right", price=Decimal("20.00"), stock=1
        )

    def test_concurrent_mutations_never_publish_a_stale_aggregate(self):
        if not connection.features.has_select_for_update:
            self.skipTest("requires row-level locking to prove the recompute race")

        stop = threading.Event()
        barrier = threading.Barrier(3)
        mismatches = []
        failures = []
        lock = threading.Lock()

        def writer(variant_id, prices, flips):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                for index in range(20):
                    variant = ProductVariant.objects.get(pk=variant_id)
                    variant.price = prices[index % len(prices)]
                    variant.is_active = flips[index % len(flips)]
                    variant.save(update_fields=["price", "is_active"])
            except Exception as exc:  # pragma: no cover - surfaced below
                with lock:
                    failures.append(repr(exc))
            finally:
                close_old_connections()

        def reader():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                while not stop.is_set():
                    for field, (stored, live) in _aggregate_snapshot(
                        self.product.pk
                    ).items():
                        if stored != live:
                            with lock:
                                mismatches.append((field, stored, live))
            except Exception as exc:  # pragma: no cover - surfaced below
                with lock:
                    failures.append(repr(exc))
            finally:
                close_old_connections()

        threads = [
            threading.Thread(
                target=writer,
                args=(self.left.pk, [Decimal("5.00"), Decimal("50.00")], [True, False]),
            ),
            threading.Thread(
                target=writer,
                args=(
                    self.right.pk,
                    [Decimal("7.00"), Decimal("70.00")],
                    [False, True],
                ),
            ),
            threading.Thread(target=reader),
        ]
        for thread in threads:
            thread.start()
        for thread in threads[:-1]:
            thread.join(timeout=30)
        stop.set()
        threads[-1].join(timeout=30)

        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrency thread hung",
        )
        self.assertEqual(failures, [])
        self.assertEqual(mismatches, [])

    def test_concurrent_reparents_leave_every_product_exact(self):
        if not connection.features.has_select_for_update:
            self.skipTest("requires row-level locking to prove the re-parent race")

        source = Product.objects.create(
            name="Re-parent Source",
            description="d",
            price=Decimal("100.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        destinations = [
            Product.objects.create(
                name=f"Re-parent Destination {index}",
                description="d",
                price=Decimal("100.00"),
                size=50,
                stock=0,
                category="Floral",
            )
            for index in range(2)
        ]

        for round_number in range(5):
            variant = ProductVariant.objects.create(
                product=source,
                name=f"Round {round_number}",
                price=Decimal("10.00"),
                stock=1,
            )
            barrier = threading.Barrier(2)
            errors = []

            def move(target_id, barrier=barrier, variant_pk=variant.pk, errors=errors):
                close_old_connections()
                try:
                    barrier.wait(timeout=10)
                    row = ProductVariant.objects.get(pk=variant_pk)
                    row.product_id = target_id
                    row.save(update_fields=["product"])
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(repr(exc))
                finally:
                    close_old_connections()

            threads = [
                threading.Thread(target=move, args=(destination.pk,))
                for destination in destinations
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            self.assertFalse(
                [thread for thread in threads if thread.is_alive()],
                "a re-parent thread hung",
            )
            self.assertEqual(errors, [])
            for product in (source, *destinations):
                product.refresh_from_db()
                expected = _expected_aggregates(product)
                self.assertEqual(
                    (
                        product.has_variants,
                        product.has_active_variants,
                        product.variant_min_price,
                    ),
                    (
                        expected["has_variants"],
                        expected["has_active_variants"],
                        expected["variant_min_price"],
                    ),
                    f"round {round_number}: {product.name}",
                )
            variant.refresh_from_db()
            variant.product = source
            variant.save(update_fields=["product"])
            variant.delete()


@tag("products")
class ProductVariantBulkUpdateGuardTests(ApiTestCase):
    def test_aggregate_chunks_are_bounded_and_complete(self):
        self.assertEqual(list(_aggregate_chunks([])), [])
        chunks = list(_aggregate_chunks(range(1200)))
        self.assertEqual([len(chunk) for chunk in chunks], [500, 500, 200])
        self.assertEqual(
            [value for chunk in chunks for value in chunk], list(range(1200))
        )

    def test_queryset_update_of_derived_columns_is_refused(self):
        product = self.make_product()
        other = self.make_product(name="Other Rose")
        for kwargs in (
            {"price": None},
            {"is_active": False},
            {"product": other},
            {"product_id": other.pk},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesMessage(
                    ValueError,
                    "ProductVariant product/price/is_active updates must go "
                    "through save()",
                ):
                    product.variants.update(**kwargs)

    def test_queryset_update_of_other_columns_still_works(self):
        product = self.make_product()
        product.variants.update(position=7)
        self.assertEqual(product.variants.get().position, 7)

    def test_queryset_bulk_update_of_derived_columns_is_refused(self):
        product = self.make_product()
        other = self.make_product(name="Other Rose")
        for field, value in (
            ("price", None),
            ("is_active", False),
            ("product", other),
            ("product_id", other.pk),
        ):
            variant = product.variants.get()
            setattr(variant, field, value)
            with self.subTest(field=field):
                with self.assertRaisesMessage(
                    ValueError,
                    "ProductVariant product/price/is_active bulk updates must go "
                    "through save()",
                ):
                    ProductVariant.objects.bulk_update([variant], [field])

    def test_queryset_bulk_update_of_other_columns_still_works(self):
        product = self.make_product()
        variants = list(product.variants.all())
        variants.append(
            ProductVariant.objects.create(
                product=product, name="Second", price=Decimal("2.00")
            )
        )
        for index, variant in enumerate(variants):
            variant.position = index + 1
        with CaptureQueriesContext(connection) as captured:
            ProductVariant.objects.bulk_update(variants, ["position"], batch_size=1)
        updates = [
            query
            for query in captured.captured_queries
            if query["sql"].lstrip().upper().startswith("UPDATE")
        ]
        self.assertEqual(len(updates), 2)
        self.assertEqual(
            list(product.variants.order_by("id").values_list("position", flat=True)),
            [1, 2],
        )


@tag("products")
class StaleInstanceAggregateTests(ApiTestCase):
    def test_a_stale_full_product_save_cannot_clobber_fresher_aggregates(self):
        product = self.make_product(name="Clobber Rose", price="50.00")
        stale = Product.objects.get(pk=product.pk)
        variant = product.variants.get()
        variant.price = Decimal("1.00")
        variant.save(update_fields=["price"])

        stale.name = "Renamed Rose"
        stale.save()

        stale.refresh_from_db()
        self.assertEqual(stale.name, "Renamed Rose")
        self.assertEqual(stale.variant_min_price, Decimal("1.00"))
        self.assertTrue(stale.has_variants)
        self.assertTrue(stale.has_active_variants)

    def test_a_stale_partial_save_of_an_aggregate_cannot_clobber_it(self):
        product = Product.objects.create(
            name="Partial Rose",
            description="d",
            price=Decimal("50.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        stale = Product.objects.get(pk=product.pk)
        self.assertFalse(stale.has_variants)
        ProductVariant.objects.create(
            product=product,
            name="Fresh",
            sku="partial-fresh",
            price=Decimal("2.00"),
            is_active=True,
        )
        self.assertTrue(Product.objects.get(pk=product.pk).has_variants)

        stale.save(update_fields=["has_variants"])

        stale.refresh_from_db()
        # Asserts the field this save actually writes: without the lock and
        # the locked-value copy, the stale False would overwrite the fresh True.
        self.assertTrue(stale.has_variants)


@tag("products")
class QuerysetMaintenanceTests(ApiTestCase):
    def test_bulk_create_refreshes_the_aggregates(self):
        product = self.make_product(name="Bulk Rose", price="50.00")
        ProductVariant.objects.bulk_create(
            [
                ProductVariant(
                    product=product,
                    name="Bulk Cheap",
                    price=Decimal("3.00"),
                    is_active=True,
                )
            ]
        )
        product.refresh_from_db()
        self.assertEqual(product.variant_min_price, Decimal("3.00"))
        self.assertTrue(product.has_active_variants)

    def test_bulk_create_forwards_batching_options(self):
        product = self.make_product(name="Batch Rose", price="50.00")
        with CaptureQueriesContext(connection) as captured:
            ProductVariant.objects.bulk_create(
                [
                    ProductVariant(
                        product=product,
                        name="Batch One",
                        sku="batch-one",
                        price=Decimal("4.00"),
                        is_active=True,
                    ),
                    ProductVariant(
                        product=product,
                        name="Batch Two",
                        sku="batch-two",
                        price=Decimal("5.00"),
                        is_active=True,
                    ),
                ],
                batch_size=1,
            )
        inserts = [
            query
            for query in captured.captured_queries
            if query["sql"].lstrip().upper().startswith("INSERT")
        ]
        self.assertEqual(len(inserts), 2)

    def test_queryset_delete_restores_the_legacy_fallback(self):
        product = self.make_product(name="Drained Rose", price="12.34")
        product.variants.all().delete()

        product.refresh_from_db()
        self.assertFalse(product.has_variants)
        self.assertFalse(product.has_active_variants)
        self.assertIsNone(product.variant_min_price)
        row = _catalogue_queryset().filter(pk=product.pk).values("from_price").first()
        self.assertEqual(row["from_price"], Decimal("12.34"))

    def test_reparenting_a_variant_refreshes_both_products(self):
        source = Product.objects.create(
            name="Source Rose",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        self.make_variant(product=source, name="Moved", price="10.00")
        destination = self.make_product(name="Destination Rose", price="20.00")
        variant = source.variants.get()

        variant.product = destination
        variant.save(update_fields=["product"])

        source.refresh_from_db()
        destination.refresh_from_db()
        self.assertFalse(source.has_variants)
        self.assertFalse(source.has_active_variants)
        self.assertIsNone(source.variant_min_price)
        self.assertTrue(destination.has_variants)
        self.assertEqual(destination.variant_min_price, Decimal("10.00"))

    def test_queryset_delete_refreshes_by_product_not_variant_id(self):
        filler = self.make_product(name="Filler Rose")
        self.make_variant(product=filler, name="Extra")
        product = self.make_product(name="Target Rose", price="12.34")
        self.assertNotEqual(product.pk, product.variants.get().pk)

        product.variants.all().delete()

        product.refresh_from_db()
        self.assertFalse(product.has_variants)

    def test_queryset_delete_of_one_product_leaves_its_sibling_exact(self):
        first = self.make_product(name="First Rose", price="10.00")
        second = self.make_product(name="Second Rose", price="20.00")
        ProductVariant.objects.filter(product=first).delete()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.has_variants)
        self.assertTrue(second.has_variants)
        self.assertEqual(second.variant_min_price, Decimal("20.00"))


@tag("products")
class RawWriterDriftTests(ApiTestCase):
    """Writers that bypass or race ``save()`` still leave the columns exact.

    The migration's ``_stale`` check runs once, during the migration; this is
    the permanent scan (#355 F5): each supported writer is applied and the
    stored columns are compared with the live aggregate in one statement.
    """

    def _assert_no_drift(self, *product_ids):
        for product_id in product_ids:
            for field, (stored, live) in _aggregate_snapshot(product_id).items():
                self.assertEqual(
                    stored, live, f"product {product_id} drifted on {field}"
                )

    def test_fk_attname_save_reparents_both_sides(self):
        source = self.make_product(name="Attname Source", price="10.00", stock=0)
        target = self.make_product(name="Attname Target", price="20.00", stock=0)
        variant = source.variants.get()
        variant.name = "Attname Mover"
        variant.save(update_fields=["name"])
        variant.product_id = target.pk
        variant.save(update_fields=["product_id"])
        self._assert_no_drift(source.pk, target.pk)

    def test_stale_instance_delete_refreshes_the_rows_product(self):
        source = self.make_product(name="Stale Source", price="10.00", stock=0)
        destination = self.make_product(
            name="Stale Destination", price="20.00", stock=0
        )
        stale = source.variants.get()
        stale.name = "Stale Mover"
        stale.save(update_fields=["name"])
        mover = ProductVariant.objects.get(pk=stale.pk)
        mover.product = destination
        mover.save(update_fields=["product"])
        stale.delete()
        self._assert_no_drift(source.pk, destination.pk)

    def test_loaddata_keeps_the_columns_exact(self):
        product = self.make_product(name="Fixture Drift Rose", price="10.00", stock=0)
        variant = product.variants.get()
        out = io.StringIO()
        call_command(
            "dumpdata", "products.ProductVariant", pks=str(variant.pk), stdout=out
        )
        payload = json.loads(out.getvalue())
        payload[0]["fields"]["price"] = "2.50"
        with tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        ) as handle:
            json.dump(payload, handle)
            path = handle.name
        try:
            call_command("loaddata", path, verbosity=0)
        finally:
            os.unlink(path)
        self._assert_no_drift(product.pk)

    def test_fuzz_matrix_keeps_the_columns_exact(self):
        rng = random.Random(20261218)
        products = [
            self.make_product(name=f"Drift Fuzz {index}", price="10.00", stock=0)
            for index in range(3)
        ]
        # Distinct variant names across products: a re-parent must not trip
        # the per-product case-insensitive name key.
        for index, product in enumerate(products):
            product.variants.all().delete()
            self.make_variant(
                product=product, name=f"Seed {index}", price="10.00", stock=1
            )
        actions = [
            "create",
            "price",
            "flip",
            "full_save",
            "delete",
            "bulk_create",
            "qs_delete",
            "reparent",
            "reparent_attname",
            "stale_delete",
            "product_save",
        ]
        for step in range(40):
            product = rng.choice(products)
            rows = list(product.variants.all())
            action = rng.choice(actions)
            if action == "create":
                ProductVariant.objects.create(
                    product=product,
                    name=f"Step {step}",
                    price=rng.choice([None, Decimal("2.00"), Decimal("9.00")]),
                    is_active=rng.choice([True, False]),
                    stock=1,
                )
            elif action == "price" and rows:
                row = rng.choice(rows)
                row.price = rng.choice([None, Decimal("1.00"), Decimal("75.50")])
                row.save(update_fields=["price"])
            elif action == "flip" and rows:
                row = rng.choice(rows)
                row.is_active = not row.is_active
                row.save(update_fields=["is_active"])
            elif action == "full_save" and rows:
                row = rng.choice(rows)
                row.stock += 1
                row.save()
            elif action == "delete" and rows:
                rng.choice(rows).delete()
            elif action == "bulk_create":
                ProductVariant.objects.bulk_create(
                    [
                        ProductVariant(
                            product=product,
                            name=f"Bulk {step}",
                            sku=f"DRIFT-BULK-{step}",
                            price=Decimal("6.00"),
                            is_active=True,
                        )
                    ]
                )
            elif action == "qs_delete" and rows:
                ProductVariant.objects.filter(pk=rng.choice(rows).pk).delete()
            elif action == "reparent" and rows:
                row = rng.choice(rows)
                row.product = rng.choice(
                    [candidate for candidate in products if candidate.pk != product.pk]
                )
                row.save(update_fields=["product"])
            elif action == "reparent_attname" and rows:
                row = rng.choice(rows)
                row.product_id = rng.choice(
                    [
                        candidate.pk
                        for candidate in products
                        if candidate.pk != product.pk
                    ]
                )
                row.save(update_fields=["product_id"])
            elif action == "stale_delete" and rows:
                stale = ProductVariant.objects.get(pk=rng.choice(rows).pk)
                mover = ProductVariant.objects.get(pk=stale.pk)
                mover.product = rng.choice(
                    [candidate for candidate in products if candidate.pk != product.pk]
                )
                mover.save(update_fields=["product"])
                stale.delete()
            elif action == "product_save":
                stale = Product.objects.get(pk=product.pk)
                stale.name = f"{stale.name}*"
                stale.save()
            self._assert_no_drift(*(candidate.pk for candidate in products))


@tag("products", "e2e")
class RawSaveLockOrderTests(TransactionTestCase):
    """A raw save takes the product row lock before writing the variant row.

    ``loaddata`` writes through ``save_base(raw=True)``: the variant row lock
    used to be taken first and only the post_save aggregate receiver locked
    the product. A concurrent variant save locks the product first and then
    waits for the same variant row, so the two writers deadlock on the
    unfixed head. The pre_save receiver must lock the product first, matching
    the product -> variant order every other writer holds (#355 r5).
    """

    def test_raw_save_and_variant_save_serialize(self):
        if connection.vendor != "postgresql":
            self.skipTest("the product/variant lock order is pinned on PostgreSQL")
        product = Product.objects.create(
            name="Raw Lock Order Rose",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        variant = ProductVariant.objects.create(
            product=product,
            name="Raw",
            sku="raw-lock-order",
            price=Decimal("8.00"),
            stock=1,
        )
        errors = []
        normal_locked = threading.Event()
        raw_pid = []
        state = threading.local()
        original_sku_save = ProductVariant._save_with_generated_sku

        def wrapped_sku_save(self, *args, **kwargs):
            if getattr(state, "normal", False):
                # The normal save holds the product row lock here (save()
                # locked the product before this write); let the raw save
                # start and prove its lock attempt overlaps ours.
                normal_locked.set()
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    pid = raw_pid[0] if raw_pid else None
                    if pid is not None:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT COUNT(*) FROM pg_locks "
                                "WHERE pid = %s AND NOT granted",
                                [pid],
                            )
                            if cursor.fetchone()[0]:
                                break
                    time.sleep(0.02)
                else:
                    raise AssertionError("the raw save never blocked on a lock")
            return original_sku_save(self, *args, **kwargs)

        def raw_save():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    raw_pid.append(cursor.fetchone()[0])
                normal_locked.wait(timeout=15)
                with transaction.atomic():
                    row = ProductVariant.objects.get(pk=variant.pk)
                    row.name = "Raw Renamed"
                    row.save_base(raw=True)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(("raw", type(exc).__name__, str(exc)[:200]))
            finally:
                close_old_connections()

        def variant_save():
            state.normal = True
            close_old_connections()
            try:
                with mock.patch.object(
                    ProductVariant, "_save_with_generated_sku", wrapped_sku_save
                ):
                    row = ProductVariant.objects.get(pk=variant.pk)
                    row.price = Decimal("12.00")
                    row.save(update_fields=["price"])
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(("normal", type(exc).__name__, str(exc)[:200]))
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=raw_save),
            threading.Thread(target=variant_save),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads), "a writer hung")
        self.assertEqual(errors, [])
        row = ProductVariant.objects.get(pk=variant.pk)
        self.assertEqual(row.name, "Raw Renamed")
        for field, (stored, live) in _aggregate_snapshot(product.pk).items():
            self.assertEqual(stored, live, f"product {product.pk} drifted on {field}")


@tag("products", "e2e")
class QuerysetDeleteReparentRaceTests(TransactionTestCase):
    def test_queryset_delete_vs_reparent(self):
        if connection.vendor != "postgresql":
            self.skipTest("the advisory lock this pins is PostgreSQL-only")
        source = Product.objects.create(
            name="Delete Race Source",
            description="d",
            price=Decimal("100.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        destination = Product.objects.create(
            name="Delete Race Destination",
            description="d",
            price=Decimal("100.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        variant = ProductVariant.objects.create(
            product=source,
            name="Racing",
            sku="racing-one",
            price=Decimal("10.00"),
            stock=1,
        )
        variant_id = variant.pk
        reparented = threading.Event()
        original_lock = ProductVariantQuerySet._lock_products

        def holds_catalogue_lock():
            # Under the fix the delete serializes on the advisory lock before
            # locking products, so the re-parent cannot finish; waiting for it
            # would only burn the timeout. At the unfixed head nothing is held
            # and the re-parent is allowed to complete inside the window.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid()"
                )
                return cursor.fetchone()[0] > 0

        def slow_lock(queryset, product_ids):
            if not holds_catalogue_lock():
                reparented.wait(timeout=10)
            return original_lock(queryset, product_ids)

        def reparent():
            close_old_connections()
            try:
                row = ProductVariant.objects.get(pk=variant_id)
                row.product = destination
                row.save(update_fields=["product"])
            except ProductVariant.NotUpdated:
                # The delete won the race; the row is already gone.
                pass
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(repr(exc))
            finally:
                reparented.set()
                close_old_connections()

        errors = []
        with mock.patch.object(ProductVariantQuerySet, "_lock_products", slow_lock):
            thread = threading.Thread(target=reparent)
            thread.start()
            ProductVariant.objects.filter(pk=variant_id).delete()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        for product in (source, destination):
            for field, (stored, live) in _aggregate_snapshot(product.pk).items():
                self.assertEqual(
                    stored,
                    live,
                    f"product {product.pk} drifted on {field}",
                )


@tag("products", "e2e")
class AdminDeleteLockOrderTests(TransactionTestCase):
    """Admin bulk delete and catalogue edits share one lock order.

    The admin bulk delete locks its product rows and only then runs the
    queryset delete, which takes the catalogue advisory lock; a catalogue
    edit takes the advisory lock and then the product row in
    ``Product.save()``. Two real connections on the unfixed head deadlock
    (PostgreSQL aborts one with "deadlock detected"); with the advisory lock
    taken first the two writers serialize (#355 P2).
    """

    def test_admin_bulk_delete_and_catalogue_edit_serialize(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        product = Product.objects.create(
            name="Admin Lock Order Rose",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        keep = ProductVariant.objects.create(
            product=product,
            name="Keep",
            sku="admin-order-keep",
            price=Decimal("8.00"),
            stock=1,
        )
        doomed = ProductVariant.objects.create(
            product=product,
            name="Doomed",
            sku="admin-order-doomed",
            price=Decimal("9.00"),
            stock=1,
        )
        request = RequestFactory().post("/admin/")
        request.user = User.objects.create_user(
            username="admin-lock-order", password="x"
        )
        variant_admin = django_admin.site._registry[ProductVariant]
        errors = []
        admin_locked = threading.Event()
        original_delete = ProductVariantQuerySet.delete

        def delete_after_edit_blocks(queryset):
            # Reached after the admin locked its product rows (both lock
            # orders pass through this queryset delete). Wait until the edit
            # thread is blocked on a lock - the advisory one once the order is
            # fixed, our product row on the unfixed head - so the writers'
            # lock attempts provably overlap before continuing.
            admin_locked.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) FROM pg_locks "
                        "WHERE NOT granted AND pid <> pg_backend_pid()"
                    )
                    if cursor.fetchone()[0]:
                        break
                time.sleep(0.01)
            return original_delete(queryset)

        def admin_delete():
            close_old_connections()
            try:
                with mock.patch.object(
                    ProductVariantQuerySet, "delete", delete_after_edit_blocks
                ):
                    variant_admin.delete_queryset(
                        request, ProductVariant.objects.filter(pk=doomed.pk)
                    )
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(("admin", type(exc).__name__, str(exc)[:200]))
            finally:
                close_old_connections()

        def catalogue_edit():
            close_old_connections()
            try:
                admin_locked.wait(timeout=10)
                with transaction.atomic():
                    lock_catalogue_aggregates()
                    list(Product.objects.select_for_update().filter(pk=product.pk))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(("edit", type(exc).__name__, str(exc)[:200]))
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=admin_delete),
            threading.Thread(target=catalogue_edit),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads), "a writer hung")
        self.assertEqual(errors, [])
        self.assertFalse(ProductVariant.objects.filter(pk=doomed.pk).exists())
        self.assertTrue(ProductVariant.objects.filter(pk=keep.pk).exists())


@tag("products")
class CatalogueLockOrderTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")
        self.product = self.make_product(
            name="Lock Order Rose", price="10.00", stock=10
        )
        self.make_variant(product=self.product, name="Second", price="4.00", stock=1)

    def test_catalogue_update_takes_the_advisory_lock_before_product_locks(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        with CaptureQueriesContext(connection) as captured:
            response = self.client.patch(
                f"/api/v1/store/products/{self.product.slug}/",
                {
                    "variants": [
                        {"name": "Default", "price": "10.00", "stock": 10},
                        {"name": "Second", "price": "5.00", "stock": 1},
                    ]
                },
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        statements = [query["sql"] for query in captured.captured_queries]
        advisory = [
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql
        ]
        product_locks = [
            index
            for index, sql in enumerate(statements)
            if "FOR NO KEY UPDATE" in sql and "products_products" in sql
        ]
        self.assertTrue(advisory, "the catalogue update took no advisory lock")
        self.assertTrue(product_locks, "the catalogue update locked no product row")
        self.assertLess(
            min(advisory),
            min(product_locks),
            "the advisory lock must precede every product row lock",
        )

    def test_admin_bulk_delete_takes_the_advisory_lock_before_product_locks(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        request = RequestFactory().post("/admin/")
        request.user = self.make_staff(username="delete-order-admin")
        variant_admin = django_admin.site._registry[ProductVariant]
        doomed = self.product.variants.order_by("id").first()
        with CaptureQueriesContext(connection) as captured:
            variant_admin.delete_queryset(
                request, ProductVariant.objects.filter(pk=doomed.pk)
            )
        statements = [query["sql"] for query in captured.captured_queries]
        advisory = [
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql
        ]
        product_locks = [
            index
            for index, sql in enumerate(statements)
            if "FOR NO KEY UPDATE" in sql and "products_products" in sql
        ]
        self.assertTrue(advisory, "the bulk delete took no advisory lock")
        self.assertTrue(product_locks, "the bulk delete locked no product row")
        self.assertLess(
            min(advisory),
            min(product_locks),
            "the advisory lock must precede every product row lock",
        )

    def test_bulk_create_takes_the_advisory_lock_before_product_locks(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        with CaptureQueriesContext(connection) as captured:
            ProductVariant.objects.bulk_create(
                [
                    ProductVariant(
                        product=self.product,
                        name="Bulk Third",
                        sku="bulk-third",
                        price=Decimal("3.00"),
                    )
                ]
            )
        statements = [query["sql"] for query in captured.captured_queries]
        advisory = [
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql
        ]
        product_locks = [
            index
            for index, sql in enumerate(statements)
            if "FOR NO KEY UPDATE" in sql and "products_products" in sql
        ]
        self.assertTrue(advisory, "bulk_create took no advisory lock")
        self.assertTrue(product_locks, "bulk_create locked no product row")
        self.assertLess(
            min(advisory),
            min(product_locks),
            "the advisory lock must precede every product row lock",
        )
