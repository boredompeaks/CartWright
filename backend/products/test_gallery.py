import base64

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Q, UniqueConstraint
from django.test import tag
from django.test.utils import CaptureQueriesContext

from common.testing import ApiTestCase
from products.models import Product, ProductImage, ProductVariant, validate_image_size
from products.serializers import (
    ProductImageSerializer,
    ProductSerializer,
    _ProductWriteSerializer,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _png(name="tiny.png", extra=b""):
    return SimpleUploadedFile(name, TINY_PNG + extra, content_type="image/png")


@tag("products")
class ProductImageModelTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Gallery Rose")

    def _image(self, **overrides):
        fields = {
            "product": self.product,
            "image": _png(),
            "alt_text": "rose",
            "position": 0,
        }
        fields.update(overrides)
        return ProductImage.objects.create(**fields)

    def test_create_and_fields(self):
        image = self._image(alt_text="Red rose", position=3, is_primary=True)
        image.refresh_from_db()
        self.assertEqual(image.product_id, self.product.pk)
        self.assertEqual(image.alt_text, "Red rose")
        self.assertEqual(image.position, 3)
        self.assertTrue(image.is_primary)
        self.assertIsNotNone(image.created_at)
        self.assertTrue(image.image.name.startswith("products/gallery/"))

    def test_second_primary_demotes_the_first(self):
        first = self._image(is_primary=True)
        second = self._image(is_primary=True)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.is_primary)
        self.assertTrue(second.is_primary)
        self.assertEqual(
            ProductImage.objects.filter(product=self.product, is_primary=True).count(),
            1,
        )

    def test_partial_unique_constraint_exists_and_is_declared(self):
        constraint = next(
            c
            for c in ProductImage._meta.constraints
            if c.name == "products_one_primary_image_per_product"
        )
        self.assertIsInstance(constraint, UniqueConstraint)
        self.assertEqual(constraint.condition, Q(is_primary=True))
        with connection.cursor() as cursor:
            names = connection.introspection.get_constraints(
                cursor, ProductImage._meta.db_table
            )
        self.assertIn("products_one_primary_image_per_product", names)

    def test_db_rejects_two_primaries_when_save_is_bypassed(self):
        self._image(is_primary=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductImage.objects.bulk_create(
                [
                    ProductImage(
                        product=self.product,
                        image=_png("second.png"),
                        is_primary=True,
                    )
                ]
            )

    def test_cascade_on_product_delete(self):
        self._image()
        product_id = self.product.pk
        self.product.delete()
        self.assertFalse(ProductImage.objects.filter(product_id=product_id).exists())

    def test_ordering_is_position_then_id(self):
        second_at_zero = self._image(position=0)
        later = self._image(position=2)
        first_at_zero = self._image(position=1)
        self.assertEqual(
            list(self.product.images.all()),
            [second_at_zero, first_at_zero, later],
        )

    def test_gallery_image_size_validator_applies(self):
        field = ProductImage._meta.get_field("image")
        self.assertIn(validate_image_size, field.validators)
        oversized = _png("big.png", extra=b"x" * (settings.MAX_UPLOAD_MB * 1024 * 1024))
        with self.assertRaises(ValidationError):
            validate_image_size(oversized)

    def test_variant_image_is_a_pool_fk_with_size_validated_on_the_pool(self):
        field = ProductVariant._meta.get_field("image")
        self.assertIs(field.remote_field.model, ProductImage)
        self.assertIs(field.remote_field.on_delete, models.SET_NULL)
        self.assertTrue(field.null)
        self.assertIn(
            validate_image_size, ProductImage._meta.get_field("image").validators
        )
        oversized = _png(
            "big-variant.png", extra=b"x" * (settings.MAX_UPLOAD_MB * 1024 * 1024)
        )
        with self.assertRaises(ValidationError):
            validate_image_size(oversized)

    def test_variant_image_saves_and_serializes_in_api(self):
        variant = self.product.variants.first()
        pool_image = ProductImage.objects.create(
            product=self.product, image=_png("variant.png"), position=0
        )
        variant.image = pool_image
        variant.save()
        variant.refresh_from_db()
        self.assertEqual(variant.image_id, pool_image.pk)

        res = self.client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["variants"][0]["id"], variant.pk)
        self.assertIn("products/gallery/", res.data["variants"][0]["image"])

    def test_string_representation(self):
        image = self._image()
        self.assertIn(str(self.product.pk), str(image))


@tag("products")
class ProductGalleryApiTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Gallery Api")

    def _add(self, position, alt, is_primary=False):
        return ProductImage.objects.create(
            product=self.product,
            image=_png(f"g{position}.png"),
            alt_text=alt,
            position=position,
            is_primary=is_primary,
        )

    def test_detail_and_list_return_ordered_gallery(self):
        c = self._add(2, "third")
        a = self._add(0, "first", is_primary=True)
        b = self._add(1, "second")

        detail = self.client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        gallery = detail.data["gallery"]
        self.assertEqual([row["id"] for row in gallery], [a.id, b.id, c.id])
        self.assertEqual(
            [row["alt_text"] for row in gallery], ["first", "second", "third"]
        )
        self.assertEqual([row["position"] for row in gallery], [0, 1, 2])
        self.assertEqual([row["is_primary"] for row in gallery], [True, False, False])
        self.assertIn("products/gallery/", gallery[0]["image"])

        listing = self.client.get("/api/v1/store/products/")
        self.assertEqual(listing.status_code, 200, listing.data)
        row = next(r for r in listing.data["results"] if r["id"] == self.product.id)
        self.assertEqual([i["id"] for i in row["gallery"]], [a.id, b.id, c.id])

    def test_gallery_is_absent_from_write_serializer(self):
        self.assertNotIn("gallery", _ProductWriteSerializer.Meta.fields)
        self.assertNotIn("gallery", _ProductWriteSerializer().fields)
        self.assertEqual(
            ProductImageSerializer.Meta.read_only_fields,
            ["id", "image", "alt_text", "position", "is_primary"],
        )

    def test_inactive_variant_visibility_unchanged_with_images(self):
        active = self.product.variants.first()
        active.image = ProductImage.objects.create(
            product=self.product, image=_png("active.png"), position=0
        )
        active.save()
        inactive = self.make_variant(
            product=self.product,
            name="Retired",
            sku="RETIRED-GALLERY",
            price="20.00",
            stock=1,
            is_active=False,
        )
        inactive.image = ProductImage.objects.create(
            product=self.product, image=_png("retired.png"), position=1
        )
        inactive.save()

        public = self.client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(public.status_code, 200, public.data)
        self.assertEqual([v["id"] for v in public.data["variants"]], [active.id])

        staff_client = self.fresh_client()
        staff = self.make_staff()
        self.api_login(staff.username, client=staff_client)
        staff_res = staff_client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(staff_res.status_code, 200, staff_res.data)
        self.assertEqual(
            {v["id"] for v in staff_res.data["variants"]},
            {active.id, inactive.id},
        )

    def test_direct_serializer_includes_gallery(self):
        a = self._add(0, "first")
        data = ProductSerializer(self.product).data
        self.assertEqual([row["id"] for row in data["gallery"]], [a.id])


@tag("products")
class ProductGalleryQueryCountTests(ApiTestCase):
    def _seed(self, count, prefix):
        products = []
        for index in range(count):
            product = self.make_product(
                name=f"{prefix} {index}", price="25.00", stock=4
            )
            self.make_variant(
                product=product,
                name="Sibling",
                sku=f"{prefix}-{index}-SIB",
                price="30.00",
                stock=2,
            )
            for position in range(2):
                ProductImage.objects.create(
                    product=product,
                    image=_png(f"{prefix}-{index}-{position}.png"),
                    position=position,
                )
            products.append(product)
        return products

    def test_list_query_count_is_constant_in_row_count(self):
        staff = self.make_staff()
        client = self.fresh_client()
        self.api_login(staff.username, client=client)

        self._seed(2, "Small List")
        with CaptureQueriesContext(connection) as small_ctx:
            res = client.get("/api/v1/store/products/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["results"]), 2)

        self._seed(10, "Large List")
        with CaptureQueriesContext(connection) as large_ctx:
            res = client.get("/api/v1/store/products/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["results"]), 12)
        self.assertEqual(
            len(large_ctx.captured_queries), len(small_ctx.captured_queries)
        )

    def test_detail_query_count_is_constant_in_image_count(self):
        self._seed(1, "Detail")
        product = Product.objects.get(name="Detail 0")
        for position in range(2, 4):
            ProductImage.objects.create(
                product=product,
                image=_png(f"detail-{position}.png"),
                position=position,
            )
        with CaptureQueriesContext(connection) as small_ctx:
            res = self.client.get(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["gallery"]), 4)

        for position in range(4, 14):
            ProductImage.objects.create(
                product=product,
                image=_png(f"detail-{position}.png"),
                position=position,
            )
        with CaptureQueriesContext(connection) as large_ctx:
            res = self.client.get(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["gallery"]), 14)
        self.assertEqual(
            len(large_ctx.captured_queries), len(small_ctx.captured_queries)
        )

    def test_admin_changelist_query_count_is_constant_in_row_count(self):
        User.objects.create_superuser(
            "gallery-admin", "gallery-admin@example.com", "S3cure-Passphrase!"
        )
        self.assertTrue(
            self.client.login(username="gallery-admin", password="S3cure-Passphrase!")
        )
        self._seed(2, "Admin Small")
        # Warm the one-time middleware/admin caches (site timezone and
        # content types) so the budget measures row scaling, not cold start.
        from backoffice.timezones import site_timezone_name

        site_timezone_name()
        self._seed(2, "Admin Warmup")
        self.assertEqual(self.client.get("/admin/products/product/").status_code, 200)

        with CaptureQueriesContext(connection) as small_ctx:
            res = self.client.get("/admin/products/product/")
        self.assertEqual(res.status_code, 200)

        self._seed(10, "Admin Large")
        with CaptureQueriesContext(connection) as large_ctx:
            res = self.client.get("/admin/products/product/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            len(large_ctx.captured_queries), len(small_ctx.captured_queries)
        )


@tag("products")
class ProductGalleryAdminTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser(
            "gallery-root", "gallery-root@example.com", "S3cure-Passphrase!"
        )
        self.assertTrue(
            self.client.login(username="gallery-root", password="S3cure-Passphrase!")
        )
        self.product = self.make_product(name="Inline Gallery")

    def test_change_page_renders_gallery_inline(self):
        res = self.client.get(f"/admin/products/product/{self.product.id}/change/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "images-TOTAL_FORMS")
        self.assertContains(res, "images-heading")
        self.assertContains(res, "Images")

    def test_variant_change_page_renders_image_field(self):
        variant = self.product.variants.first()
        res = self.client.get(f"/admin/products/productvariant/{variant.pk}/change/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'name="image"')

    def test_admin_inline_image_upload_works(self):
        res = self.client.post(
            f"/admin/products/product/{self.product.id}/change/",
            {
                "name": self.product.name,
                "description": self.product.description,
                "price": str(self.product.price),
                "size": str(self.product.size),
                "stock": str(self.product.stock),
                "category": self.product.category,
                "images-TOTAL_FORMS": "1",
                "images-INITIAL_FORMS": "0",
                "images-MIN_NUM_FORMS": "0",
                "images-MAX_NUM_FORMS": "1000",
                "images-0-image": _png("uploaded.png"),
                "images-0-alt_text": "Uploaded alt",
                "images-0-position": "1",
                "stock_movements-TOTAL_FORMS": "0",
                "stock_movements-INITIAL_FORMS": "0",
                "stock_movements-MIN_NUM_FORMS": "0",
                "stock_movements-MAX_NUM_FORMS": "1000",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        created = ProductImage.objects.get(product=self.product)
        self.assertEqual(created.alt_text, "Uploaded alt")
        self.assertEqual(created.position, 1)
        self.assertTrue(created.image.name.startswith("products/gallery/"))
