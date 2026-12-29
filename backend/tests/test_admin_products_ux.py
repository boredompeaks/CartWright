"""Product admin UX: unified gallery, slug preview/tips, stock adjustment modes."""

import base64
from pathlib import Path

from django.contrib.admin.models import LogEntry
from django.contrib.admin.utils import flatten_fieldsets
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import tag
from django.urls import reverse

from common.testing import ApiTestCase
from products.admin import ProductAdmin, ProductImageInline
from products.models import ProductImage, StockMovement

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
PASSWORD = "S3cure-Passphrase!"


def _png(name="tiny.png"):
    return SimpleUploadedFile(name, TINY_PNG, content_type="image/png")


def _changelist_payload(products, **extra):
    payload = {
        "action": "adjust_stock",
        "_selected_action": [str(product.pk) for product in products],
        "select_across": "0",
    }
    payload.update(extra)
    return payload


@tag("products")
class ProductAdminGalleryUxTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "ux-root", "ux-root@example.com", PASSWORD
        )
        self.client.force_login(self.root)
        self.product = self.make_product(name="UX Rose")
        self.change_url = reverse(
            "admin:products_product_change", args=[self.product.pk]
        )

    def _payload(self, **extra):
        payload = {
            "name": self.product.name,
            "description": self.product.description,
            "price": str(self.product.price),
            "size": str(self.product.size),
            "category": self.product.category,
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "stock_movements-MIN_NUM_FORMS": "0",
            "stock_movements-MAX_NUM_FORMS": "1000",
        }
        payload.update(extra)
        return payload

    def _new_images(self, count, primary_index=None):
        payload = {
            "images-TOTAL_FORMS": str(count),
            "images-INITIAL_FORMS": "0",
            "images-MIN_NUM_FORMS": "0",
            "images-MAX_NUM_FORMS": "10",
        }
        for index in range(count):
            payload[f"images-{index}-image"] = _png(f"photo-{index}.png")
            payload[f"images-{index}-alt_text"] = f"Photo {index}"
            payload[f"images-{index}-position"] = str(index)
            if index == primary_index:
                payload[f"images-{index}-is_primary"] = "on"
        return payload

    def _existing_images_payload(self, images, **overrides):
        payload = {
            "images-TOTAL_FORMS": str(len(images)),
            "images-INITIAL_FORMS": str(len(images)),
            "images-MIN_NUM_FORMS": "0",
            "images-MAX_NUM_FORMS": "10",
        }
        for index, image in enumerate(images):
            payload[f"images-{index}-id"] = str(image.pk)
            payload[f"images-{index}-product"] = str(self.product.pk)
            payload[f"images-{index}-alt_text"] = image.alt_text
            payload[f"images-{index}-position"] = str(image.position)
            if image.is_primary:
                payload[f"images-{index}-is_primary"] = "on"
        payload.update(overrides)
        return payload

    def _image(self, name, position=0, is_primary=False, alt_text="Photo"):
        return ProductImage.objects.create(
            product=self.product,
            image=_png(name),
            alt_text=alt_text,
            position=position,
            is_primary=is_primary,
        )

    def test_change_page_has_one_images_inline_and_no_legacy_image_field(self):
        res = self.client.get(self.change_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "images-TOTAL_FORMS")
        self.assertContains(res, 'id="images-group"')
        self.assertContains(res, "images-heading")
        self.assertContains(res, "Images")
        self.assertNotContains(res, "Product images")
        self.assertNotContains(res, 'name="image"')
        self.assertNotContains(res, 'name="image_preview"')
        for column in ("preview", "image", "alt_text", "position", "is_primary"):
            self.assertContains(res, f"column-{column}")
        self.assertNotIn("image", flatten_fieldsets(ProductAdmin.fieldsets))
        self.assertNotIn("image_preview", flatten_fieldsets(ProductAdmin.fieldsets))
        self.assertEqual(ProductImageInline.verbose_name_plural, "Images")
        self.assertEqual(ProductImageInline.max_num, 10)
        self.assertEqual(
            ProductImageInline.fields,
            ("preview", "image", "alt_text", "position", "is_primary"),
        )

    def test_preview_renders_thumbnail_and_delete_removes_the_row(self):
        image = self._image("thumb.png", alt_text="Thumb")
        res = self.client.get(self.change_url)
        self.assertContains(res, image.image.url)
        self.assertContains(res, "height:40px")

        res = self.client.post(
            self.change_url,
            self._payload(
                **self._existing_images_payload([image], **{"images-0-DELETE": "on"})
            ),
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.assertFalse(ProductImage.objects.filter(pk=image.pk).exists())

    def test_eleven_images_are_refused_and_ten_are_accepted(self):
        res = self.client.post(
            self.change_url, self._payload(**self._new_images(11, primary_index=0))
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "at most 10 images")
        self.assertEqual(ProductImage.objects.count(), 0)

        res = self.client.post(
            self.change_url, self._payload(**self._new_images(10, primary_index=0))
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.assertEqual(ProductImage.objects.filter(product=self.product).count(), 10)

    def test_existing_plus_new_images_over_ten_is_refused(self):
        images = [
            self._image(f"existing-{index}.png", position=index) for index in range(10)
        ]
        payload = self._existing_images_payload(
            images,
            **{
                "images-TOTAL_FORMS": "11",
                "images-10-image": _png("eleventh.png"),
                "images-10-alt_text": "Eleventh",
                "images-10-position": "10",
            },
        )
        res = self.client.post(self.change_url, self._payload(**payload))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "at most 10 images")
        self.assertEqual(ProductImage.objects.filter(product=self.product).count(), 10)

    def test_primary_gallery_image_updates_legacy_product_image(self):
        first = self._image("first.png", position=0)
        second = self._image("second.png", position=5)
        payload = self._existing_images_payload(
            [first, second], **{"images-1-is_primary": "on"}
        )
        res = self.client.post(self.change_url, self._payload(**payload))
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.product.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(second.is_primary)
        self.assertEqual(self.product.image.name, second.image.name)

    def test_emptying_the_gallery_clears_legacy_product_image(self):
        image = self._image("only.png")
        self.product.image = image.image.name
        self.product.save(update_fields=["image"])
        payload = self._existing_images_payload([image], **{"images-0-DELETE": "on"})
        res = self.client.post(self.change_url, self._payload(**payload))
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.product.refresh_from_db()
        self.assertFalse(self.product.image)

    def test_compat_shim_post_without_gallery_keys_leaves_legacy_image_alone(self):
        legacy = self.make_product(name="Legacy Rose", image=_png("legacy.png"))
        before = legacy.image.name
        res = self.client.post(
            reverse("admin:products_product_change", args=[legacy.pk]),
            {
                "name": "Legacy Rose",
                "description": legacy.description,
                "price": str(legacy.price),
                "size": str(legacy.size),
                "category": legacy.category,
                "stock_movements-TOTAL_FORMS": "0",
                "stock_movements-INITIAL_FORMS": "0",
                "stock_movements-MIN_NUM_FORMS": "0",
                "stock_movements-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        legacy.refresh_from_db()
        self.assertEqual(legacy.image.name, before)


@tag("products")
class ProductFormSlugAndTipsTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "ux-js-root", "ux-js-root@example.com", PASSWORD
        )
        self.client.force_login(self.root)

    def _js(self):
        found = finders.find("backoffice/product-form.js")
        self.assertIsNotNone(found)
        return Path(found).read_text()

    def test_product_change_form_includes_static_js_and_base_assets(self):
        res = self.client.get(reverse("admin:products_product_add"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "backoffice/product-form.js")
        self.assertContains(res, "backoffice/tooltips.js")
        self.assertContains(res, "backoffice/theme.js")
        self.assertContains(res, "backoffice/backoffice.css")

    def test_slug_label_and_help_are_merchant_friendly_and_panel_is_gone(self):
        res = self.client.get(reverse("admin:products_product_add"))
        self.assertContains(res, "Web address")
        self.assertContains(
            res, "Preview generated from the product name; saved automatically."
        )
        self.assertNotContains(res, "URL handle")
        self.assertNotContains(res, "About these fields")

    def test_product_form_js_previews_slug_and_injects_tooltip_triggers(self):
        js = self._js()
        for marker in (
            "id_name",
            "slugify",
            "bo-tip",
            "product.slug",
            "product.hsn_code",
            "product.tax_code",
            "product.variants",
            "product.images",
            "Add up to 10 photos to the product image pool; the primary one "
            "is shown first.",
        ):
            self.assertIn(marker, js)
        for removed in ("product.price", "product.stock", "product.size"):
            self.assertNotIn(removed, js)
        res = self.client.get(reverse("admin:products_product_add"))
        self.assertNotContains(res, 'data-bo-tip-key="product.slug"')
        self.assertNotContains(res, 'data-bo-tip-key="product.images"')


@tag("products")
class StockAdjustModeTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "ux-stock-root", "ux-stock-root@example.com", PASSWORD
        )
        self.client.force_login(self.root)
        self.product = self.make_product(name="Stock Rose", stock=100)
        self.url = reverse("admin:products_product_changelist")

    def _adjust(self, products=None, **extra):
        products = products or [self.product]
        payload = _changelist_payload(
            products,
            apply="1",
            reason="correction",
            note="count",
        )
        payload.update(extra)
        return self.client.post(self.url, payload, follow=True)

    def test_action_page_renders_mode_choices_and_ledger_copy(self):
        res = self.client.post(
            self.url, _changelist_payload([self.product]), follow=True
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'name="mode"')
        self.assertContains(res, "Add or remove")
        self.assertContains(res, "Set total to")
        self.assertContains(res, "inventory ledger")
        self.assertContains(res, "Adjusting stock for the following 1 product(s)")

    def test_relative_add_without_mode_still_writes_delta_movement(self):
        res = self._adjust(delta="25")
        self.assertEqual(res.status_code, 200)
        variant = self.product.variants.get()
        self.assertEqual(variant.stock, 125)
        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.delta, 25)
        self.assertEqual(movement.stock_after, 125)
        self.assertContains(res, "Stock adjusted (+25)")

    def test_absolute_higher_writes_the_real_delta_and_audit_message(self):
        res = self._adjust(mode="set", delta="500")
        self.assertEqual(res.status_code, 200)
        variant = self.product.variants.get()
        self.assertEqual(variant.stock, 500)
        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.delta, 400)
        self.assertEqual(movement.stock_after, 500)
        self.assertEqual(movement.reason, "correction")
        self.assertEqual(movement.note, "count")
        self.assertContains(res, "Stock set to 500 for 1 product(s).")
        self.assertTrue(
            LogEntry.objects.filter(
                user=self.root, change_message="Bulk action: stock set to 500."
            ).exists()
        )

    def test_absolute_lower_writes_a_negative_movement(self):
        self._adjust(mode="set", delta="40")
        variant = self.product.variants.get()
        self.assertEqual(variant.stock, 40)
        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.delta, -60)
        self.assertEqual(movement.stock_after, 40)

    def test_absolute_equal_writes_no_movement_and_reports_info(self):
        res = self._adjust(mode="set", delta="100")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.product.variants.get().stock, 100)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertContains(res, "already at 100")

    def test_absolute_set_skips_only_rows_already_at_target(self):
        other = self.make_product(name="Already Rose", stock=500)
        res = self._adjust(products=[self.product, other], mode="set", delta="500")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.product.variants.get().stock, 500)
        self.assertEqual(other.variants.get().stock, 500)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 1)
        self.assertEqual(StockMovement.objects.filter(product=other).count(), 0)
        self.assertContains(res, "1 already at 500")

    def test_absolute_negative_total_is_rejected_by_the_form(self):
        res = self._adjust(mode="set", delta="-5")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Stock total cannot be negative")
        self.assertEqual(self.product.variants.get().stock, 100)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_absolute_refuses_a_multi_variant_product(self):
        self.make_variant(product=self.product, name="Second", price="10.00", stock=1)
        res = self._adjust(mode="set", delta="500")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "requires an explicit variant")
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(self.product.variants.get(name="Default").stock, 100)
