"""Variant-authority cutover invariants.

Product = what it is; ProductVariant = what the customer buys. The API is a
strict cutover (no legacy product-field write fallback), variant images point
into the product's ProductImage pool, and the data migration backfills
variantless products and moves legacy variant image files into the pool.
"""

import csv
import importlib
import io
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext

from common.roles import ROLE_CATALOGUE, sync_role_groups
from common.testing import ApiTestCase
from ops.models import SiteSettings
from products.models import Product, ProductImage, ProductVariant
from products.serializers import ProductSerializer


def _png_bytes():
    import base64

    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
        "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    )


def _png(name="pool.png"):
    from django.core.files.uploadedfile import SimpleUploadedFile

    return SimpleUploadedFile(name, _png_bytes(), content_type="image/png")


@tag("products")
class ProductVariantImageModelTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Authority Rose")
        self.other = self.make_product(name="Other Rose")
        self.variant = self.product.variants.get()

    def test_variant_image_is_nullable_set_null_fk_into_the_pool(self):
        field = ProductVariant._meta.get_field("image")
        self.assertIsInstance(field, models.ForeignKey)
        self.assertIs(field.remote_field.model, ProductImage)
        self.assertIs(field.remote_field.on_delete, models.SET_NULL)
        self.assertTrue(field.null)
        self.assertTrue(field.blank)

        pool = ProductImage.objects.create(
            product=self.product, image=_png(), position=0
        )
        self.variant.image = pool
        self.variant.save()
        pool.delete()
        self.variant.refresh_from_db()
        self.assertIsNone(self.variant.image_id)

    def test_variant_cannot_point_at_another_products_image(self):
        foreign = ProductImage.objects.create(
            product=self.other, image=_png("foreign.png"), position=0
        )
        self.variant.image = foreign
        with self.assertRaises(ValidationError):
            self.variant.save()
        with self.assertRaises(ValidationError):
            ProductVariant.objects.create(
                product=self.product,
                name="Foreign Image",
                sku="FOREIGN-IMG",
                image=foreign,
            )

    def test_name_unique_per_product_and_weight_size_persist(self):
        variant = self.make_variant(
            product=self.product,
            name="100 ml",
            sku="AUTH-100",
            price="12.00",
            stock=2,
            size_value=Decimal("100.00"),
            size_unit="ml",
            weight_grams=140,
        )
        variant.refresh_from_db()
        self.assertEqual(variant.size_value, Decimal("100.00"))
        self.assertEqual(variant.size_unit, "ml")
        self.assertEqual(variant.weight_grams, 140)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_variant(product=self.product, name="100 ML", sku="AUTH-100-CAPS")


@tag("products")
class VariantAuthorityReadTests(ApiTestCase):
    def test_product_read_has_no_size_and_variant_payload_is_complete(self):
        product = self.make_product(name="Read Rose", price="30.00", stock=3)
        variant = product.variants.get()
        pool = ProductImage.objects.create(
            product=product, image=_png(), alt_text="pool", position=0, is_primary=True
        )
        variant.image = pool
        variant.weight_grams = 95
        variant.size_value = Decimal("50.00")
        variant.size_unit = "ml"
        variant.save()
        product.image = pool.image.name
        product.save(update_fields=["image"])

        res = self.client.get(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("size", res.data)
        self.assertEqual(res.data["image"], product.image.url)
        self.assertEqual([row["id"] for row in res.data["gallery"]], [pool.id])
        body = res.data["variants"][0]
        for key in (
            "name",
            "sku",
            "size_value",
            "size_unit",
            "weight_grams",
            "image",
            "is_active",
            "position",
        ):
            self.assertIn(key, body)
        self.assertEqual(body["weight_grams"], 95)
        self.assertEqual(body["image"], pool.image.url)

    def test_price_and_stock_are_strictly_active_variant_derived(self):
        product = self.make_product(name="Strict Rose", price="99.00", stock=50)
        # The fixture default variant (99.00 / 50) is replaced by explicit rows.
        product.variants.all().delete()
        self.make_variant(
            product=product, name="Cheap", sku="CHEAP-1", price="10.00", stock=2
        )
        self.make_variant(
            product=product, name="Dear", sku="DEAR-1", price="25.00", stock=3
        )
        self.make_variant(
            product=product,
            name="Retired",
            sku="RETIRED-1",
            price="1.00",
            stock=99,
            is_active=False,
        )
        res = self.client.get(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "10.00")
        self.assertEqual(res.data["stock"], 5)

        # A variantless product has NO legacy product-column fallback.
        legacy = Product.objects.create(
            name="Legacy Read",
            description="No variants.",
            price=Decimal("12.34"),
            size=50,
            stock=7,
            category="Floral",
        )
        res = self.client.get(f"/api/v1/store/products/{legacy.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIsNone(res.data["price"])
        self.assertEqual(res.data["stock"], 0)
        self.assertFalse(res.data["in_stock"])
        self.assertEqual(res.data["variants"], [])
        self.assertNotIn("size", res.data)


@tag("products")
class VariantAuthorityWriteTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")

    def _payload(self, name="Strict Rose"):
        return {
            "name": name,
            "description": "A fragrance.",
            "category": "Floral",
            "variants": [{"name": "Default", "price": "10.00", "stock": 2}],
        }

    def test_create_without_variants_is_400_and_creates_nothing(self):
        payload = self._payload("No Variants Rose")
        payload.pop("variants")
        res = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("variants", res.data.get("details", {}))
        self.assertFalse(Product.objects.filter(name="No Variants Rose").exists())

    def test_product_level_forbidden_and_unknown_keys_are_400(self):
        forbidden = {
            "price": "10.00",
            "stock": 3,
            "size": 50,
            "weight_grams": 100,
            "image": "x.png",
            "tax_code": "standard",
            "hsn_code": "3304",
            "mystery": "nope",
        }
        for key, value in forbidden.items():
            with self.subTest(key=key):
                payload = self._payload(f"Forbidden {key}")
                payload[key] = value
                res = self.client.post(
                    "/api/v1/store/products/", payload, format="json"
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertIn(key, res.data.get("details", {}))
                self.assertFalse(
                    Product.objects.filter(name=f"Forbidden {key}").exists()
                )

    def test_variant_tax_and_unknown_keys_are_400(self):
        for key, value in (
            ("tax_code", "standard"),
            ("hsn_code", "3304"),
            ("mystery", "x"),
        ):
            with self.subTest(key=key):
                payload = self._payload(f"Variant Key {key}")
                payload["variants"][0][key] = value
                res = self.client.post(
                    "/api/v1/store/products/", payload, format="json"
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertIn("variants", res.data.get("details", res.data))
                self.assertFalse(
                    Product.objects.filter(name=f"Variant Key {key}").exists()
                )

    def test_valid_create_carries_weight_and_size_and_duplicate_names_are_400(self):
        payload = self._payload("Valid Variant Rose")
        payload["variants"] = [
            {
                "name": "Small",
                "price": "5.00",
                "stock": 1,
                "size_value": "50.00",
                "size_unit": "ml",
                "weight_grams": 90,
                "position": 0,
            },
            {
                "name": "Large",
                "price": "9.00",
                "stock": 2,
                "size_value": "100.00",
                "size_unit": "ml",
                "weight_grams": 150,
                "position": 1,
            },
        ]
        res = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["price"], "5.00")
        self.assertEqual(res.data["stock"], 3)
        self.assertEqual(
            {v["name"]: v["weight_grams"] for v in res.data["variants"]},
            {"Small": 90, "Large": 150},
        )

        dup = self._payload("Duplicate Variant Rose")
        dup["variants"] = [
            {"name": "Same", "price": "1.00", "stock": 1},
            {"name": " same ", "price": "2.00", "stock": 2},
        ]
        res = self.client.post("/api/v1/store/products/", dup, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(Product.objects.filter(name="Duplicate Variant Rose").exists())

    def test_update_metadata_without_variants_and_foreign_image_rejected(self):
        product = self.make_product(name="Update Rose")
        pool = ProductImage.objects.create(
            product=product, image=_png("own.png"), position=0
        )
        variant = product.variants.get()

        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"description": "Metadata only."},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["description"], "Metadata only.")
        self.assertEqual(res.data["variants"][0]["id"], variant.id)

        other = self.make_product(name="Foreign Pool Rose")
        foreign = ProductImage.objects.create(
            product=other, image=_png("foreign.png"), position=0
        )
        bad = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {
                "variants": [
                    {
                        "name": variant.name,
                        "price": "10.00",
                        "stock": 2,
                        "image": foreign.pk,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(bad.status_code, 400, bad.data)
        self.assertIn("variants", bad.data.get("details", {}))

        good = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {
                "variants": [
                    {
                        "name": variant.name,
                        "price": "10.00",
                        "stock": 2,
                        "image": pool.pk,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(good.status_code, 200, good.data)
        self.assertEqual(good.data["variants"][0]["image"], pool.image.url)
        variant.refresh_from_db()
        self.assertEqual(variant.image_id, pool.pk)

    def test_create_with_variant_image_pk_is_rejected(self):
        other = self.make_product(name="Pool Owner")
        pool = ProductImage.objects.create(
            product=other, image=_png("owner.png"), position=0
        )
        payload = self._payload("Image On Create")
        payload["variants"][0]["image"] = pool.pk
        res = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(Product.objects.filter(name="Image On Create").exists())

    def test_stock_change_gate_via_nested_variants_is_preserved(self):
        groups = sync_role_groups()
        editor = User.objects.create_user(
            "authority-catalogue",
            "authority-catalogue@example.com",
            "S3cure-Passphrase!",
            is_staff=True,
        )
        editor.groups.add(groups[ROLE_CATALOGUE])
        client = self.fresh_client()
        self.api_login(editor.username, client=client)
        product = self.make_product(name="Gate Authority Rose", stock=5)
        url = f"/api/v1/store/products/{product.slug}/"

        denied = client.patch(
            url,
            {"variants": [{"name": "Default", "price": "10.00", "stock": 9}]},
            format="json",
        )
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertEqual(product.variants.get().stock, 5)

        ok = client.patch(
            url,
            {"variants": [{"name": "Default", "price": "10.00", "stock": 5}]},
            format="json",
        )
        self.assertEqual(ok.status_code, 200, ok.data)


@tag("products")
class VariantAuthorityAdminTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "authority-root", "authority-root@example.com", "S3cure-Passphrase!"
        )
        self.client.force_login(self.root)

    def _management(self, **overrides):
        payload = {
            "name": "Admin Variant Rose",
            "category": "Floral",
            "description": "Added through the admin.",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "stock_movements-MIN_NUM_FORMS": "0",
            "stock_movements-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }
        payload.update(overrides)
        return payload

    def test_product_form_has_no_legacy_fields_and_explicit_sections(self):
        res = self.client.get("/admin/products/product/add/")
        self.assertEqual(res.status_code, 200)
        for field in ("price", "stock", "size", "weight_grams", "image"):
            with self.subTest(field=field):
                self.assertNotContains(res, f'name="{field}"')
        self.assertContains(res, "Product — what it is")
        self.assertContains(res, "Variants — what customers buy")
        self.assertContains(res, "variants-TOTAL_FORMS")
        self.assertContains(res, 'name="tax_code"')
        self.assertContains(res, 'name="hsn_code"')
        self.assertContains(res, "HSN code")

    @override_settings(TAX_REGIME="EU-VAT")
    def test_tax_fields_are_shown_under_vat_regime_too(self):
        res = self.client.get("/admin/products/product/add/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'name="tax_code"')
        self.assertContains(res, 'name="hsn_code"')
        self.assertNotContains(res, "HSN code (GST)")

    def test_variant_admin_is_tax_free_and_images_are_product_scoped(self):
        product = self.make_product(name="Scoped Variant Rose")
        other = self.make_product(name="Foreign Variant Rose")
        own = ProductImage.objects.create(
            product=product, image=_png("own.png"), position=0
        )
        foreign = ProductImage.objects.create(
            product=other, image=_png("foreign.png"), position=0
        )
        variant = product.variants.get()

        res = self.client.get("/admin/products/productvariant/add/")
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'name="tax_code"')
        self.assertNotContains(res, 'name="hsn_code"')
        self.assertNotContains(res, 'name="stock"')

        request = RequestFactory().get("/admin/products/productvariant/")
        request.user = self.root
        form = admin.site._registry[ProductVariant].get_form(request, variant)(
            instance=variant
        )
        self.assertEqual(list(form.fields["image"].queryset), [own])
        self.assertNotIn(foreign, form.fields["image"].queryset)

    def test_admin_add_requires_at_least_one_variant(self):
        res = self.client.post(
            "/admin/products/product/add/",
            self._management(
                **{
                    "variants-TOTAL_FORMS": "0",
                    "variants-INITIAL_FORMS": "0",
                    "variants-MIN_NUM_FORMS": "0",
                    "variants-MAX_NUM_FORMS": "1000",
                }
            ),
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "at least one variant")
        self.assertFalse(Product.objects.filter(name="Admin Variant Rose").exists())

    def test_admin_add_with_variant_creates_both_rows(self):
        res = self.client.post(
            "/admin/products/product/add/",
            self._management(
                **{
                    "variants-TOTAL_FORMS": "1",
                    "variants-INITIAL_FORMS": "0",
                    "variants-MIN_NUM_FORMS": "0",
                    "variants-MAX_NUM_FORMS": "1000",
                    "variants-0-name": "Small",
                    "variants-0-sku": "ADMIN-SMALL",
                    "variants-0-price": "12.50",
                    "variants-0-size_value": "50.00",
                    "variants-0-size_unit": "ml",
                    "variants-0-weight_grams": "80",
                    "variants-0-is_active": "on",
                    "variants-0-position": "0",
                }
            ),
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        product = Product.objects.get(name="Admin Variant Rose")
        variant = product.variants.get()
        self.assertEqual(variant.name, "Small")
        self.assertEqual(variant.sku, "ADMIN-SMALL")
        self.assertEqual(variant.price, Decimal("12.50"))
        self.assertEqual(variant.weight_grams, 80)

    def test_catalogue_role_can_manage_variants_inline(self):
        sync_role_groups()
        catalogue = User.objects.create_user(
            "authority-cat",
            "authority-cat@example.com",
            "S3cure-Passphrase!",
            is_staff=True,
        )
        catalogue.groups.add(Group.objects.get(name=ROLE_CATALOGUE))
        self.client.force_login(catalogue)

        res = self.client.get("/admin/products/product/add/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "variants-TOTAL_FORMS")

        refused = self.client.post(
            "/admin/products/product/add/",
            self._management(
                **{
                    "variants-TOTAL_FORMS": "0",
                    "variants-INITIAL_FORMS": "0",
                    "variants-MIN_NUM_FORMS": "0",
                    "variants-MAX_NUM_FORMS": "1000",
                }
            ),
        )
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "at least one variant")
        self.assertFalse(Product.objects.filter(name="Admin Variant Rose").exists())

        created = self.client.post(
            "/admin/products/product/add/",
            self._management(
                **{
                    "variants-TOTAL_FORMS": "1",
                    "variants-INITIAL_FORMS": "0",
                    "variants-MIN_NUM_FORMS": "0",
                    "variants-MAX_NUM_FORMS": "1000",
                    "variants-0-name": "50ml",
                    "variants-0-sku": "CAT-50",
                    "variants-0-price": "15.00",
                    "variants-0-size_value": "50.00",
                    "variants-0-size_unit": "ml",
                    "variants-0-is_active": "on",
                    "variants-0-position": "0",
                }
            ),
        )
        self.assertEqual(created.status_code, 302, created.content[:2000])
        product = Product.objects.get(name="Admin Variant Rose")
        variant = product.variants.get()
        self.assertEqual((variant.name, variant.sku), ("50ml", "CAT-50"))
        self.assertEqual(variant.price, Decimal("15.00"))

    def test_admin_inline_rejects_a_foreign_product_image(self):
        product = self.make_product(name="Inline Own Rose")
        other = self.make_product(name="Inline Foreign Rose")
        ProductImage.objects.create(product=product, image=_png("own.png"), position=0)
        foreign = ProductImage.objects.create(
            product=other, image=_png("foreign.png"), position=0
        )
        variant = product.variants.get()
        res = self.client.post(
            f"/admin/products/product/{product.pk}/change/",
            {
                "name": product.name,
                "category": product.category,
                "description": product.description,
                "variants-TOTAL_FORMS": "1",
                "variants-INITIAL_FORMS": "1",
                "variants-MIN_NUM_FORMS": "0",
                "variants-MAX_NUM_FORMS": "1000",
                "variants-0-id": str(variant.pk),
                "variants-0-name": variant.name,
                "variants-0-sku": variant.sku,
                "variants-0-price": "10.00",
                "variants-0-image": str(foreign.pk),
                "variants-0-is_active": "on",
                "variants-0-position": "0",
                "stock_movements-TOTAL_FORMS": "0",
                "stock_movements-INITIAL_FORMS": "0",
                "stock_movements-MIN_NUM_FORMS": "0",
                "stock_movements-MAX_NUM_FORMS": "1000",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 200)
        variant.refresh_from_db()
        self.assertIsNone(variant.image_id)

    def test_export_is_variant_rows_with_store_timezone_dates_and_constant_queries(
        self,
    ):
        SiteSettings.objects.update_or_create(
            pk=1, defaults={"timezone": "Asia/Kolkata"}
        )
        product = self.make_product(name="Export Rose", price="20.00", stock=4)
        variant = product.variants.get()
        variant.size_value = Decimal("50.00")
        variant.size_unit = "ml"
        variant.weight_grams = 110
        variant.save()
        stamp = datetime(2026, 1, 1, 17, 0, tzinfo=UTC)
        Product.objects.filter(pk=product.pk).update(created_at=stamp)

        admin_obj = admin.site._registry[Product]
        request = RequestFactory().post("/admin/products/product/")
        request.user = self.root
        with CaptureQueriesContext(connection) as ctx:
            response = admin_obj.export_csv(
                request, Product.objects.filter(pk=product.pk)
            )
            body = b"".join(response.streaming_content).decode()
        parsed = list(csv.reader(io.StringIO(body)))
        self.assertEqual(
            parsed[0],
            [
                "product_id",
                "product_name",
                "product_slug",
                "product_category",
                "product_is_active",
                "variant_id",
                "variant_name",
                "variant_sku",
                "variant_price",
                "variant_stock",
                "variant_size_value",
                "variant_size_unit",
                "variant_weight_grams",
                "variant_is_active",
                "created_at",
            ],
        )
        row = parsed[1]
        self.assertEqual(row[1], "Export Rose")
        self.assertEqual(row[5], str(variant.id))
        self.assertEqual(row[8], "20.00")
        self.assertEqual(row[9], "4")
        self.assertEqual(row[10], "50.00")
        self.assertEqual(row[11], "ml")
        self.assertEqual(row[12], "110")
        self.assertEqual(row[14], "2026-01-01 22:30:00+05:30")
        self.assertLessEqual(len(ctx.captured_queries), 5)

        many = [self.make_product(name=f"Export Bulk {i}") for i in range(8)]
        with CaptureQueriesContext(connection) as more_ctx:
            response = admin_obj.export_csv(
                request, Product.objects.filter(pk__in=[p.pk for p in many])
            )
            b"".join(response.streaming_content)
        self.assertEqual(len(more_ctx.captured_queries), len(ctx.captured_queries))


MIGRATION_BEFORE = ("products", "0030_productvariant_image_productimage")
MIGRATION_GALLERY = ("products", "0031_backfill_product_gallery")
MIGRATION_SCHEMA = ("products", "0032_variant_authority_schema")
MIGRATION_CUTOVER = ("products", "0033_variant_authority_data")


@tag("migrations")
class VariantCutoverMigrationTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_forward_backfill_moves_images_and_is_idempotent_and_reversible(self):
        graph = MigrationLoader(connection).graph
        self.assertIn(MIGRATION_SCHEMA, graph.nodes)
        self.assertIn(MIGRATION_CUTOVER, graph.nodes)
        self.assertIn(MIGRATION_SCHEMA, graph.node_map[MIGRATION_CUTOVER].parents)
        self.assertIn(MIGRATION_GALLERY, graph.node_map[MIGRATION_SCHEMA].parents)
        self.assertIn(MIGRATION_BEFORE, graph.node_map[MIGRATION_GALLERY].parents)
        try:
            self._migrate([MIGRATION_BEFORE])
            apps = (
                MigrationExecutor(connection)
                .loader.project_state([MIGRATION_BEFORE])
                .apps
            )
            Product0 = apps.get_model("products", "Product")
            Variant0 = apps.get_model("products", "ProductVariant")

            legacy = Product0.objects.create(
                name="Legacy Backfill",
                slug="legacy-backfill",
                description="No variant rows.",
                price=Decimal("12.34"),
                size=50,
                stock=7,
                weight_grams=180,
                category="Floral",
            )
            with_image = Product0.objects.create(
                name="Image Mover",
                slug="image-mover",
                description="Has a legacy variant image.",
                price=Decimal("5.00"),
                size=30,
                stock=2,
                category="Floral",
            )
            moved = Variant0.objects.create(
                product=with_image,
                name="Old Photo",
                sku="OLD-PHOTO",
                price=Decimal("5.00"),
                stock=2,
                image="products/variants/old-photo.png",
            )
            Product0.objects.filter(pk=with_image.pk).update(image="products/front.png")

            def assert_both_photos_once():
                self.assertEqual(
                    sorted(
                        ProductImage.objects.filter(
                            product_id=with_image.pk
                        ).values_list("image", "is_primary")
                    ),
                    [
                        ("products/front.png", True),
                        ("products/variants/old-photo.png", False),
                    ],
                )
                self.assertEqual(
                    Product.objects.values_list("image", flat=True).get(
                        pk=with_image.pk
                    ),
                    "products/front.png",
                )

            self._migrate(self._leaves())
            assert_both_photos_once()

            backfilled = Product.objects.get(pk=legacy.pk)
            self.assertEqual(backfilled.variants.count(), 1)
            default = backfilled.variants.get()
            self.assertEqual(default.name, "Default")
            self.assertEqual(default.price, Decimal("12.34"))
            self.assertEqual(default.stock, 7)
            self.assertEqual(default.size_value, Decimal("50.00"))
            self.assertEqual(default.weight_grams, 180)
            self.assertTrue(default.is_active)

            variant = ProductVariant.objects.get(pk=moved.pk)
            self.assertIsNotNone(variant.image_id)
            self.assertEqual(variant.image.product_id, with_image.pk)
            self.assertEqual(
                variant.image.image.name, "products/variants/old-photo.png"
            )
            self.assertEqual(
                variant.legacy_image.name, "products/variants/old-photo.png"
            )

            # Idempotent forward: a second run creates no duplicate rows.
            module = importlib.import_module(
                "products.migrations.0033_variant_authority_data"
            )
            state_apps = (
                MigrationExecutor(connection).loader.project_state(self._leaves()).apps
            )
            editor = SimpleNamespace(connection=connection)
            variant_count = ProductVariant.objects.count()
            image_count = ProductImage.objects.count()
            module.forward_variant_cutover(state_apps, editor)
            self.assertEqual(ProductVariant.objects.count(), variant_count)
            self.assertEqual(ProductImage.objects.count(), image_count)

            # Reverse restores the legacy image pointer and keeps the
            # backfilled variants (documented non-destructive reverse).
            self._migrate([MIGRATION_BEFORE])
            apps_after = (
                MigrationExecutor(connection)
                .loader.project_state([MIGRATION_BEFORE])
                .apps
            )
            Variant0After = apps_after.get_model("products", "ProductVariant")
            restored = Variant0After.objects.get(pk=moved.pk)
            self.assertEqual(restored.image.name, "products/variants/old-photo.png")
            self.assertTrue(Product0.objects.filter(pk=legacy.pk).exists())

            # The variant photo stayed pooled, so the gallery is not empty;
            # applying again must still restore the product's own photo.
            self._migrate(self._leaves())
            assert_both_photos_once()
        finally:
            self._migrate(self._leaves())


@tag("products")
class ProductSerializerVariantPayloadTests(ApiTestCase):
    def test_serializer_direct_variant_payload_has_no_size_and_weight(self):
        product = self.make_product(name="Direct Serializer Rose")
        variant = product.variants.get()
        variant.weight_grams = 42
        variant.save()
        data = ProductSerializer(product).data
        self.assertNotIn("size", data)
        self.assertEqual(data["variants"][0]["weight_grams"], 42)
        self.assertIsNone(data["variants"][0]["image"])
