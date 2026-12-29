"""The variant cutover: migrated, old-code-written and new rows all sell at a
real price, and stock moves once."""

from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from cart.models import Cart, CartItem
from common.testing import ApiTestCase
from orders.checkout.cart_lines import public_unit_price
from orders.models import Order, OrderItem
from products import admin as products_admin
from products import variant_backfill
from products.models import Product, ProductImage, ProductVariant, StockMovement
from shipping.lifecycle import _decrement_cod_sale_stock

BEFORE = ("products", "0030_productvariant_image_productimage")
SCHEMA = ("products", "0032_variant_authority_schema")
DATA = ("products", "0033_variant_authority_data")


def legacy_product(model, slug, **fields):
    values = {"price": Decimal("100.00"), "size": 50, "stock": 5} | fields
    return model.objects.create(
        name=slug, slug=slug, description="d", category="c", **values
    )


class CutoverMigrationTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(self.migrate)
        self.migrate(BEFORE)
        apps = MigrationExecutor(connection).loader.project_state([BEFORE]).apps
        self.Product = apps.get_model("products", "Product")
        self.Variant = apps.get_model("products", "ProductVariant")

    def migrate(self, target=None):
        executor = MigrationExecutor(connection)
        executor.migrate([target] if target else executor.loader.graph.leaf_nodes())

    def listed(self, query):
        cache.clear()
        response = self.client.get(f"/api/v1/store/products/?{query}")
        return [(row["slug"], row["price"]) for row in response.json()["results"]]

    def pictured(self):
        product = legacy_product(self.Product, "pictured")
        self.Variant.objects.create(
            product=product,
            name="v",
            sku="pictured-v",
            price=Decimal("20.00"),
            image="products/variants/x.jpg",
        )

    def test_migrated_products_are_priced_in_the_catalogue(self):
        legacy_product(self.Product, "cheap", price=Decimal("10.00"))
        legacy_product(self.Product, "dear", price=Decimal("300.00"))
        # Variants present but aggregates never refreshed: a database that
        # already ran 0033 as first written.
        self.migrate(DATA)
        self.migrate()

        self.assertEqual(
            self.listed("ordering=-price"), [("dear", "300.00"), ("cheap", "10.00")]
        )
        self.assertEqual(self.listed("min_price=50"), [("dear", "300.00")])

    def test_unrepresentable_legacy_values_do_not_abort_the_migration(self):
        legacy_product(self.Product, "negative", price=Decimal("-5.00"))
        legacy_product(self.Product, "free", price=Decimal("0.00"))
        legacy_product(self.Product, "wide", size=10**6)
        self.migrate()

        rows = {
            row.product.slug: (row.price, row.size_value)
            for row in ProductVariant.objects.select_related("product")
        }
        self.assertEqual(rows["negative"], (None, Decimal("50.00")))
        self.assertEqual(rows["free"], (None, Decimal("50.00")))
        self.assertEqual(rows["wide"], (Decimal("100.00"), None))

    def test_old_code_still_finds_its_image_column(self):
        self.pictured()
        self.migrate()

        with connection.cursor() as cursor:
            cursor.execute("SELECT image FROM products_productvariant")
            self.assertEqual(cursor.fetchall(), [("products/variants/x.jpg",)])

    def test_reverse_then_forward_pools_each_image_once(self):
        self.pictured()
        self.migrate()
        self.migrate(BEFORE)
        self.migrate()

        pooled = ProductImage.objects.get()
        self.assertEqual(ProductVariant.objects.get().image_id, pooled.pk)

    def test_an_interrupted_data_migration_keeps_its_work_and_finishes(self):
        for slug in ("a", "b", "c"):
            legacy_product(self.Product, slug)
        self.migrate(SCHEMA)
        create = variant_backfill._create_default_variant

        def killed_on_b(model, product, alias):
            if product.slug == "b":
                raise KeyboardInterrupt
            create(model, product, alias)

        with patch.object(variant_backfill, "_create_default_variant", killed_on_b):
            with self.assertRaises(KeyboardInterrupt):
                self.migrate()
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM products_productvariant")
            self.assertEqual(cursor.fetchone()[0], 1)

        self.migrate()
        self.assertEqual(ProductVariant.objects.count(), 3)


class BackfillCommandTests(ApiTestCase):
    def run_command(self):
        call_command("backfill_variants", stdout=StringIO())

    def test_repairs_a_product_old_code_created_and_can_be_repeated(self):
        product = legacy_product(Product, "late")
        self.run_command()
        self.run_command()

        product.refresh_from_db()
        variant = product.variants.get()
        self.assertEqual((variant.price, variant.stock), (Decimal("100.00"), 5))
        self.assertEqual(product.variant_min_price, Decimal("100.00"))

    def test_a_photo_old_code_uploaded_gets_its_gallery_row_once(self):
        product = legacy_product(Product, "late-photo", image="products/late.png")
        self.run_command()
        self.run_command()

        self.assertEqual(
            list(product.images.values_list("image", "is_primary")),
            [("products/late.png", True)],
        )

    def test_does_not_bring_back_a_photo_staff_removed(self):
        variant = self.make_variant(price=Decimal("5.00"))
        ProductVariant.objects.filter(pk=variant.pk).update(
            legacy_image="products/variants/x.jpg"
        )
        self.run_command()
        variant.refresh_from_db()
        self.assertEqual(variant.image.image.name, "products/variants/x.jpg")

        variant.image = None
        variant.save(update_fields=["image"])
        self.run_command()
        variant.refresh_from_db()
        self.assertIsNone(variant.image_id)


class UnpricedNeverSellsTests(ApiTestCase):
    def test_no_variant_or_no_positive_price_is_not_sellable(self):
        bare = legacy_product(Product, "bare")
        self.assertIsNone(public_unit_price(bare))
        zero = self.make_variant(product=bare, price=Decimal("0.00"))
        self.assertIsNone(public_unit_price(bare))
        self.assertIsNone(public_unit_price(bare, zero))

    def test_checkout_refuses_a_variantless_product(self):
        self.make_user("buyer")
        _, token = self.api_login("buyer")
        self.auth(token)
        # Cart add refuses such a product, so the line predates that gate.
        self.seed_session_cart([])
        CartItem.objects.create(
            cart=Cart.objects.get(), product=legacy_product(Product, "bare")
        )

        response = self.checkout()

        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Order.objects.exists())


class ProductAdminTests(ApiTestCase):
    def setUp(self):
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "x")
        )
        self.data = {
            "name": "bare",
            "category": "c",
            "description": "d",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
        }

    def test_an_add_without_variant_keys_saves_nothing(self):
        self.client.post("/admin/products/product/add/", self.data)

        self.assertFalse(Product.objects.exists())

    def test_a_save_takes_the_catalogue_lock_before_the_product_row(self):
        product = self.make_product()
        calls = []
        save = Product.save

        def recording_save(instance, *args, **kwargs):
            calls.append("product")
            save(instance, *args, **kwargs)

        with (
            patch.object(
                products_admin,
                "lock_catalogue_aggregates",
                lambda: calls.append("catalogue"),
            ),
            patch.object(Product, "save", recording_save),
        ):
            self.client.post(f"/admin/products/product/{product.pk}/change/", self.data)

        self.assertEqual(calls[:2], ["catalogue", "product"])


class CodReplayTests(ApiTestCase):
    def deduct_three_times(self, *item_variants):
        order = Order.objects.create(
            guest_email="g@example.com",
            guest_token="t" * 40,
            full_name="x",
            phone="9999999999",
            address="a",
            city="c",
            state="s",
            pincode="560001",
            total_amount=Decimal("20.00"),
        )
        for variant in item_variants:
            OrderItem.objects.create(
                order=order,
                product=self.product,
                variant=variant,
                price=Decimal("10.00"),
                quantity=2,
                subtotal=Decimal("20.00"),
            )
        for _ in range(3):
            _decrement_cod_sale_stock(
                order,
                SimpleNamespace(tracking_number="T1"),
                reason=StockMovement.Reason.CORRECTION,
                prefix="cod-qc",
            )

    def setUp(self):
        self.product = self.make_product(stock=5)
        self.variant = self.product.variants.get()

    def stock(self):
        self.variant.refresh_from_db()
        return self.variant.stock

    def test_an_unnamed_line_is_deducted_once(self):
        self.deduct_three_times(None)

        self.assertEqual(self.stock(), 3)

    def test_unnamed_and_named_lines_of_one_variant_are_both_deducted(self):
        self.deduct_three_times(None, self.variant)

        self.assertEqual(self.stock(), 1)
