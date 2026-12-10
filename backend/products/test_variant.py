from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, models
from django.db.models import DecimalField
from django.test import tag

from common.admin import RoleAwareModelAdmin
from common.testing import ApiTestCase
from products.models import ProductVariant, products


@tag("products")
class ProductVariantSchemaTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        self.other_product = self.make_product(name="Oud Royale")

    def make_variant(self, product=None, sku="RA-STD-001", **overrides):
        fields = dict(
            product=product or self.product,
            name="Standard 50ml",
            sku=sku,
            price=Decimal("449.00"),
            stock=7,
        )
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
                "sku",
                "price",
                "stock",
                "created_at",
                "updated_at",
            },
        )

    def test_fk_targets_product_with_cascade_and_reverse_accessor(self):
        field = ProductVariant._meta.get_field("product")
        self.assertIs(field.related_model, products)
        self.assertIs(field.remote_field.on_delete, models.CASCADE)

        variant = self.make_variant()
        self.assertIn(variant, self.product.variants.all())

        # Explicit deletion policy: the catalogue child goes with the parent; what orders keep is the
        # OrderItem snapshot, not a live FK row.
        self.product.delete()
        self.assertEqual(ProductVariant.objects.count(), 0)

    def test_price_is_exact_decimal_money_and_optional(self):
        field = ProductVariant._meta.get_field("price")
        self.assertIsInstance(field, DecimalField)
        self.assertEqual((field.max_digits, field.decimal_places), (10, 2))
        self.assertTrue(field.null)

        priced = self.make_variant(sku="RA-DELUXE-002")
        priced.refresh_from_db()
        self.assertEqual(priced.price, Decimal("449.00"))

        bare = self.make_variant(sku="RA-PLAIN-003", price=None)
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
        fields = dict(
            product=product or self.product,
            name="Standard 50ml",
            sku=sku,
        )
        fields.update(overrides)
        return ProductVariant.objects.create(**fields)

    def test_sku_is_globally_unique_across_products(self):
        self.assertTrue(ProductVariant._meta.get_field("sku").unique)
        self.make_variant(sku="SHARED-001")
        self.assertEqual(ProductVariant.objects.count(), 1)

        with self.assertRaises(IntegrityError):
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
class ProductVariantStockBoundaryTests(ApiTestCase):
    """products.stock stays the ONLY order-time authority: checkout and verify_payment never read ProductVariant.stock, so variant rows cannot change order behaviour."""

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

        self.make_user("buyer")
        self.api_login("buyer")
        self.razorpay_mock()
        self.seed_session_cart([(product, 1)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)

        payment = self.client.post(
            "/api/orders/payment/", {"order_id": res.data["id"]}, format="json"
        )
        self.assertEqual(payment.status_code, 200, payment.data)
        verified = self.client.post(
            "/api/orders/payment/verify/",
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
        self.assertEqual(product.stock, 9)
        self.assertEqual(variant.stock, 0)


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
