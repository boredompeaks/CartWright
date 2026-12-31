from decimal import Decimal
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, models, transaction
from django.db.models import DecimalField
from django.test import TransactionTestCase, tag

from cart.models import Cart, CartItem
from common.admin import RoleAwareModelAdmin
from common.testing import ApiTestCase
from orders.models import OrderItem
from products.models import (
    Product,
    ProductVariant,
    RestockNotification,
    StockMovement,
    StockReservation,
)


def _field_names(model):
    """Field names on the model, including relations; test-only probe."""
    return {field.name for field in model._meta.get_fields()}


@tag("products")
class ProductVariantSchemaTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        self.other_product = self.make_product(name="Oud Royale")

    def make_variant(self, product=None, sku="RA-STD-001", **overrides):
        fields = {
            "product": product or self.product,
            "name": "Standard 50ml",
            "sku": sku,
            "price": Decimal("449.00"),
            "stock": 7,
        }
        fields.update(overrides)
        return ProductVariant.objects.create(**fields)

    def test_field_set_is_pinned(self):
        names = {field.name for field in ProductVariant._meta.concrete_fields}
        self.assertEqual(
            names,
            {
                "id",
                "product",
                "name",
                "image",
                "legacy_image",
                "sku",
                "price",
                "stock",
                "is_active",
                "tax_code",
                "hsn_code",
                "position",
                "size_value",
                "size_unit",
                "weight_grams",
                "created_at",
                "updated_at",
            },
        )

    def test_fk_targets_product_with_cascade_and_reverse_accessor(self):
        field = ProductVariant._meta.get_field("product")
        self.assertIs(field.related_model, Product)
        self.assertIs(field.remote_field.on_delete, models.CASCADE)

        variant = self.make_variant()
        self.assertIn(variant, self.product.variants.all())

        # Explicit deletion policy: the catalogue child goes with the parent; what orders keep is the
        # OrderItem snapshot, not a live FK row.
        product_id = self.product.pk
        self.product.delete()
        self.assertFalse(ProductVariant.objects.filter(product_id=product_id).exists())

    def test_price_is_exact_decimal_money_and_optional(self):
        field = ProductVariant._meta.get_field("price")
        self.assertIsInstance(field, DecimalField)
        self.assertEqual((field.max_digits, field.decimal_places), (10, 2))
        self.assertTrue(field.null)

        priced = self.make_variant(sku="RA-DELUXE-002", name="Deluxe 100ml")
        priced.refresh_from_db()
        self.assertEqual(priced.price, Decimal("449.00"))

        bare = self.make_variant(sku="RA-PLAIN-003", name="Plain", price=None)
        bare.refresh_from_db()
        self.assertIsNone(bare.price)

    def test_created_and_updated_timestamps_are_distinct(self):
        variant = self.make_variant()
        created = variant.created_at
        self.assertIsNotNone(created)
        self.assertIsNotNone(variant.updated_at)

        variant.name = "Deluxe 100ml"
        variant.save()
        variant.refresh_from_db()

        self.assertEqual(variant.created_at, created)
        self.assertGreaterEqual(variant.updated_at, created)

    def test_string_representation_names_product_and_sku(self):
        variant = self.make_variant()
        self.assertEqual(str(variant), f"Rose Aurum - Standard 50ml ({variant.sku})")


@tag("products")
class ProductVariantSkuUniquenessTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        self.other_product = self.make_product(name="Oud Royale")

    def make_variant(self, product=None, sku="RA-STD-001", **overrides):
        fields = {
            "product": product or self.product,
            "name": "Standard 50ml",
            "sku": sku,
        }
        fields.update(overrides)
        return ProductVariant.objects.create(**fields)

    def test_sku_is_globally_unique_across_products(self):
        self.assertTrue(ProductVariant._meta.get_field("sku").unique)
        self.make_variant(sku="SHARED-001")
        self.assertEqual(ProductVariant.objects.filter(sku="SHARED-001").count(), 1)

        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_variant(product=self.other_product, sku="SHARED-001")

    def test_sku_unique_constraint_lands_at_the_db_level(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, ProductVariant._meta.db_table
            )
        sku_constraints = [
            info for info in constraints.values() if info["columns"] == ["sku"]
        ]
        self.assertTrue(
            any(info["unique"] for info in sku_constraints),
            f"no unique constraint on sku: {sku_constraints}",
        )


@tag("products")
class ProductVariantAdditiveFieldTests(ApiTestCase):
    """V1 fields are additive: they describe a variant but do not move the product-level authority yet."""

    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")

    def test_new_fields_carry_the_additive_defaults(self):
        # task: T-20261120-005 — keep the base run an assertion: on base the
        # fields are absent, so this fails here instead of at the first
        # AttributeError below.
        self.assertTrue(
            {"is_active", "position", "size_value", "size_unit"}.issubset(
                _field_names(ProductVariant)
            )
        )
        variant = self.make_variant(product=self.product, name="50 ml", sku="RA-50")
        self.assertEqual(variant.product_id, self.product.pk)
        variant.refresh_from_db()
        self.assertTrue(variant.is_active)
        self.assertEqual(variant.position, 0)
        self.assertIsNone(variant.size_value)
        self.assertEqual(variant.size_unit, "")

        is_active = ProductVariant._meta.get_field("is_active")
        sku = ProductVariant._meta.get_field("sku")
        position = ProductVariant._meta.get_field("position")
        size_value = ProductVariant._meta.get_field("size_value")
        size_unit = ProductVariant._meta.get_field("size_unit")
        self.assertIsInstance(is_active, models.BooleanField)
        self.assertTrue(is_active.default)
        # task: T-20261120-005 — blank is part of the contract, not a form
        # detail: a blank SKU is the save-time generation trigger and a blank
        # position is the legal "unordered" value.
        self.assertTrue(sku.blank)
        self.assertIsInstance(position, models.PositiveSmallIntegerField)
        self.assertEqual(position.default, 0)
        self.assertTrue(position.blank)
        self.assertIsInstance(size_value, DecimalField)
        self.assertEqual((size_value.max_digits, size_value.decimal_places), (8, 2))
        self.assertTrue(size_value.null)
        self.assertTrue(size_value.blank)
        self.assertIsInstance(size_unit, models.CharField)
        self.assertEqual(size_unit.max_length, 8)
        self.assertTrue(size_unit.blank)

    def test_explicit_values_persist(self):
        # task: T-20261120-005 — same base-falsifiability guard: the base model
        # rejects the new keyword arguments, so assert their presence first.
        self.assertTrue(
            {"is_active", "position", "size_value"}.issubset(
                _field_names(ProductVariant)
            )
        )
        variant = self.make_variant(
            product=self.product,
            name="100 ml",
            sku="RA-100",
            is_active=False,
            position=3,
            size_value=Decimal("100.00"),
            size_unit="ml",
        )
        self.assertEqual(variant.product_id, self.product.pk)
        variant.refresh_from_db()
        self.assertFalse(variant.is_active)
        self.assertEqual(variant.position, 3)
        self.assertEqual(variant.size_value, Decimal("100.00"))
        self.assertEqual(variant.size_unit, "ml")

    def test_make_product_fixture_creates_a_default_variant(self):
        product = self.make_product(name="Bridge Rose", price="10.00", stock=3)
        # task: T-20261120-005 — getattr keeps the base run red as an
        # assertion (the fields do not exist there) instead of an
        # AttributeError that the falsifiability checker cannot classify.
        self.assertEqual(product.variants.count(), 1)
        variant = product.variants.get()
        self.assertEqual(variant.name, "Default")
        self.assertEqual(variant.sku, f"LEGACY-{product.pk:06d}")
        self.assertEqual(variant.price, Decimal("10.00"))
        self.assertEqual(variant.stock, 3)
        self.assertIs(getattr(variant, "is_active", None), True)
        self.assertEqual(getattr(variant, "position", None), 0)
        self.assertIsNone(getattr(variant, "size_value", "missing"))
        self.assertEqual(getattr(variant, "size_unit", "missing"), "")


@tag("products")
class VariantForeignKeyTests(ApiTestCase):
    """V1 adds nullable variant pointers only; no existing reader or writer moves."""

    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        # task: T-20261120-005 — create the pointer target directly so setUp
        # also succeeds on a base tree without the fixture-side variant bridge.
        self.variant = ProductVariant.objects.create(
            product=self.product, name="Standard 50ml", sku="RA-STD-001"
        )

    def test_every_new_fk_is_nullable_and_targets_the_variant(self):
        expectations = {
            CartItem: (models.CASCADE, "cart_items"),
            OrderItem: (models.PROTECT, "order_items"),
            StockMovement: (models.PROTECT, "stock_movements"),
            StockReservation: (models.CASCADE, "stock_reservations"),
            RestockNotification: (models.CASCADE, "restock_notifications"),
        }
        # task: T-20261120-005 — assert the column exists before get_field,
        # so the base run fails by assertion rather than FieldDoesNotExist.
        for model in expectations:
            self.assertIn("variant", _field_names(model))
        for model, (on_delete, related_name) in expectations.items():
            field = model._meta.get_field("variant")
            self.assertIs(field.remote_field.model, ProductVariant)
            self.assertIs(field.remote_field.on_delete, on_delete)
            self.assertTrue(field.null)
            self.assertTrue(field.blank)
            self.assertEqual(field.remote_field.related_name, related_name)

    def test_cart_item_keeps_working_with_a_null_variant_and_accepts_one(self):
        # task: T-20261120-005 — base has no variant pointer, so fail on the
        # contract before the AttributeError on item.variant would fire.
        self.assertIn("variant", _field_names(CartItem))
        cart = Cart.objects.create(session_id="variant-fk-cart")
        item = CartItem.objects.create(cart=cart, product=self.product)
        self.assertIsNone(item.variant)

        item.variant = self.variant
        item.save(update_fields=["variant"])
        item.refresh_from_db()
        self.assertEqual(item.variant, self.variant)


@tag("products")
class ProductVariantNameUniquenessTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")

    def test_case_insensitive_duplicate_name_on_one_product_is_rejected(self):
        # task: T-20261120-005 — the constraint is the invariant; asserting it
        # first makes base red by assertion instead of a missing test helper.
        self.assertIn(
            "uniq_product_variant_name_ci",
            {constraint.name for constraint in ProductVariant._meta.constraints},
        )
        self.make_variant(product=self.product, name="50 ml", sku="RA-50")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_variant(product=self.product, name="50 ML", sku="RA-50-CAPS")

    def test_same_name_is_allowed_across_products(self):
        # task: T-20261120-005 — pin both halves of the per-product key: the
        # same name must be rejected inside one product before the cross-
        # product case proves the key is scoped, not global.
        ProductVariant.objects.create(
            product=self.product, name="Intra 50 ml", sku="RA-50"
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductVariant.objects.create(
                product=self.product, name="INTRA 50 ML", sku="RA-50-CAPS"
            )

        other = self.make_product(name="Oud Royale")
        first = ProductVariant.objects.create(
            product=self.product, name="50 ml", sku="RA-50-X"
        )
        second = ProductVariant.objects.create(product=other, name="50 ml", sku="OR-50")
        self.assertEqual((first.name, second.name), ("50 ml", "50 ml"))

    def test_constraint_is_declared_under_the_pinned_name(self):
        self.assertIn(
            "uniq_product_variant_name_ci",
            {constraint.name for constraint in ProductVariant._meta.constraints},
        )


@tag("products")
class ProductVariantSkuGenerationTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")

    def test_blank_sku_is_generated_from_product_slug_and_name(self):
        # task: T-20261120-005 — create through the model directly so the
        # base run reaches the SKU assertion, not a missing test helper.
        variant = ProductVariant.objects.create(
            product=self.product, name="50 ml", sku=""
        )
        self.assertEqual(variant.sku, "rose-aurum-50-ml")
        variant.refresh_from_db()
        self.assertEqual(variant.sku, "rose-aurum-50-ml")

    def test_explicit_sku_always_wins(self):
        # task: T-20261120-005 — prove the generation branch exists before
        # proving it leaves an explicit merchant SKU alone; on base the blank
        # row stores "" and this assertion is the red one.
        generated = ProductVariant.objects.create(
            product=self.product, name="50 ml", sku=""
        )
        self.assertEqual(generated.sku, "rose-aurum-50-ml")

        variant = ProductVariant.objects.create(
            product=self.product, name="Explicit 100 ml", sku="MERCHANT-SKU-1"
        )
        self.assertEqual(variant.sku, "MERCHANT-SKU-1")

    def test_generated_collision_gets_a_suffix_outside_the_existing_row(self):
        ProductVariant.objects.create(
            product=self.product, name="50 ml", sku="rose-aurum-50-ml"
        )
        variant = ProductVariant.objects.create(
            product=self.product, name="50-ml", sku=""
        )
        self.assertEqual(variant.sku, "rose-aurum-50-ml-2")
        self.assertEqual(ProductVariant.objects.filter(product=self.product).count(), 3)

    def test_generated_sku_stays_inside_the_column_bound(self):
        product = self.make_product(name="x" * 100)
        variant = ProductVariant.objects.create(product=product, name="y" * 100, sku="")
        self.assertEqual(len(variant.sku), 64)

    def test_long_generated_collision_keeps_the_suffix_inside_the_bound(self):
        # task: T-20261120-005 — the suffix branch, not just the first
        # candidate, must truncate against the column bound: a long product
        # slug plus two names that share their first 64 generated characters
        # forces the "-2" walk with a base longer than the column.
        product = self.make_product(name="x" * 100)
        first = ProductVariant.objects.create(product=product, name="a" * 100, sku="")
        # Assert the first candidate before the second insert: on base the
        # blank stays "" and this fails by assertion instead of a unique-SKU
        # IntegrityError on the second row.
        self.assertEqual(len(first.sku), 64)
        second = ProductVariant.objects.create(
            product=product, name="a" * 99 + "b", sku=""
        )
        self.assertTrue(second.sku.endswith("-2"))
        self.assertEqual(len(second.sku), 64)
        self.assertNotEqual(first.sku, second.sku)

    def test_non_sku_integrity_error_is_not_retried(self):
        # task: T-20261120-005 — anchor on the generation branch first, so a
        # base tree without it fails this assertion instead of passing the
        # "no retry" half trivially.
        generated = ProductVariant.objects.create(
            product=self.product, name="Generated First", sku=""
        )
        self.assertEqual(generated.sku, "rose-aurum-generated-first")

        # Finite side effects: the mutant that flips the retry guard would
        # otherwise loop forever on a always-raising mock and time out
        # instead of failing the assertion.
        with patch.object(
            models.Model,
            "save",
            side_effect=[IntegrityError("some other constraint"), None],
        ) as save_mock:
            with self.assertRaises(IntegrityError):
                ProductVariant.objects.create(
                    product=self.product, name="Broken", sku=""
                )
        self.assertEqual(save_mock.call_count, 1)

    def test_sku_integrity_error_is_retried_once(self):
        # task: T-20261120-005 — the retry half of the guard: a SKU collision
        # advances to the next candidate. Finite side effects keep the mutant
        # that flips this branch from looping forever on the mock.
        self.assertTrue(ProductVariant._meta.get_field("sku").blank)
        with patch.object(
            models.Model,
            "save",
            side_effect=[
                IntegrityError("UNIQUE constraint failed: products_productvariant.sku"),
                None,
            ],
        ) as save_mock:
            variant = ProductVariant.objects.create(
                product=self.product, name="Retry Once", sku=""
            )
        self.assertEqual(save_mock.call_count, 2)
        self.assertTrue(variant.sku.endswith("-2"))


@tag("products")
class ProductVariantSkuGenerationRaceTests(TransactionTestCase):
    """Two separate connections, blank SKUs, one product: the retry walk must keep both rows distinct."""

    def test_two_threads_with_blank_skus_generate_distinct_skus(self):
        import threading

        from django.db import OperationalError, close_old_connections

        product = Product.objects.create(
            name="Contended Variant Product",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        barrier = threading.Barrier(2)
        errors = []

        def worker(name):
            close_old_connections()
            try:
                barrier.wait()
                ProductVariant.objects.create(product=product, name=name)
            except Exception as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=worker, args=(name,))
            for name in ("Thread Alpha", "Thread Beta")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        if connection.vendor == "postgresql":
            self.assertEqual(errors, [])
            rows = ProductVariant.objects.filter(product=product)
            self.assertEqual(rows.count(), 2)
            self.assertEqual(len(set(rows.values_list("sku", flat=True))), 2)
        else:
            # SQLite serialises writes; an engine-level OperationalError is
            # acceptable, a retry-path IntegrityError is not.
            for exc in errors:
                self.assertIsInstance(exc, OperationalError)


@tag("products")
class ProductVariantStockBoundaryTests(ApiTestCase):
    """#108/#130 slice E inverted the boundary: the bought variant's stock
    is the order-time authority, a zero-stock sibling variant neither
    blocks nor is consumed by a checkout naming the stocked variant."""

    def test_stock_defaults_to_zero(self):
        product = self.make_product(name="Rose Aurum")
        variant = ProductVariant.objects.create(
            product=product, name="Bare", sku="RA-BARE-001", price=None
        )
        self.assertEqual(variant.stock, 0)

    def test_zero_stock_variant_never_blocks_or_consumes_a_checkout(self):
        product = self.make_product(name="Inert Rose")
        variant = ProductVariant.objects.create(
            product=product, name="Standard", sku="IR-STD-001", stock=0
        )
        default_variant = product.variants.get(name="Default")

        self.make_user("buyer")
        self.api_login("buyer")
        self.razorpay_mock()
        self.client.get("/api/v1/store/cart/")
        res = self.client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "variant_id": default_variant.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)

        payment = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": res.data["id"]}, format="json"
        )
        self.assertEqual(payment.status_code, 200, payment.data)
        verified = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": res.data["id"],
                "razorpay_order_id": "order_TEST0001",
                "razorpay_payment_id": "pay_TEST0001",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)

        product.refresh_from_db()
        variant.refresh_from_db()
        default_variant.refresh_from_db()
        # The sale decrements the bought variant only; the zero-stock
        # sibling and the frozen legacy column are untouched.
        self.assertEqual(default_variant.stock, 9)
        self.assertEqual(variant.stock, 0)
        self.assertEqual(product.stock, 10)


@tag("products")
class ProductVariantAdminTests(ApiTestCase):
    def test_variant_is_registered_with_a_role_aware_modeladmin(self):
        # #112: was a bare ModelAdmin pinning the bypass (Django perms, not
        # the role capability map, decided access); now mirrors ProductAdmin.
        registration = admin.site._registry[ProductVariant]
        self.assertIsInstance(registration, RoleAwareModelAdmin)
        self.assertEqual(
            registration.capability_map,
            {
                "view": "products.read",
                "add": "products.write",
                "change": "products.write",
                "delete": "products.publish",
            },
        )

    def test_variant_changelist_is_reachable(self):
        User.objects.create_superuser(
            "vadmin", "vadmin@example.com", "S3cure-Passphrase!"
        )
        self.assertTrue(
            self.client.login(username="vadmin", password="S3cure-Passphrase!")
        )
        product = self.make_product(name="Rose Aurum")
        ProductVariant.objects.create(
            product=product, name="Standard 50ml", sku="RA-STD-001"
        )
        res = self.client.get("/admin/products/productvariant/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "RA-STD-001")


@tag("products")
class ProductVariantAdminStockVisibilityTests(ApiTestCase):
    """ProductVariant.stock is inert, so an editable admin box would advertise inventory the store does not enforce; the column stays for a later reconciliation."""

    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        self.variant = ProductVariant.objects.create(
            product=self.product,
            name="Standard 50ml",
            sku="RA-STD-001",
            stock=5,
        )
        User.objects.create_superuser(
            "vadmin", "vadmin@example.com", "S3cure-Passphrase!"
        )
        self.assertTrue(
            self.client.login(username="vadmin", password="S3cure-Passphrase!")
        )

    def test_stock_is_hidden_from_the_add_and_change_forms(self):
        add = self.client.get("/admin/products/productvariant/add/")
        change = self.client.get(
            f"/admin/products/productvariant/{self.variant.pk}/change/"
        )
        self.assertEqual(add.status_code, 200)
        self.assertEqual(change.status_code, 200)
        for response in (add, change):
            self.assertNotContains(response, 'name="stock"')
            self.assertNotContains(response, 'id="id_stock"')

    def test_changelist_has_no_stock_column(self):
        res = self.client.get("/admin/products/productvariant/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "RA-STD-001")
        self.assertNotContains(res, "column-stock")

    def test_admin_change_post_cannot_write_the_inert_stock(self):
        res = self.client.post(
            f"/admin/products/productvariant/{self.variant.pk}/change/",
            {
                "product": self.product.pk,
                "name": self.variant.name,
                "sku": self.variant.sku,
                "price": "",
                "stock": "99",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 5)

    def test_admin_add_post_creates_with_the_zero_default_not_posted_stock(self):
        res = self.client.post(
            "/admin/products/productvariant/add/",
            {
                "product": self.product.pk,
                "name": "Deluxe 100ml",
                "sku": "RA-DLX-002",
                "price": "",
                "stock": "99",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        created = ProductVariant.objects.get(sku="RA-DLX-002")
        self.assertEqual(created.stock, 0)
