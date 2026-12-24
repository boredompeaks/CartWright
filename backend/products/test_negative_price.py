from decimal import Decimal

from django.contrib.auth.models import User
from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, ProductVariant

ADMIN_PASSWORD = "S3cure-Passphrase!"
PRODUCT_URL = "/api/v1/store/products/"
NON_NEGATIVE = "Ensure this value is greater than or equal to 0."


def _product_payload(name, price, **extra):
    payload = {
        "name": name,
        "description": "A fragrance with rose and musk notes.",
        "price": price,
        "size": 50,
        "stock": 1,
        "category": "Floral",
    }
    payload.update(extra)
    return payload


@tag("products")
class ProductPriceValidationTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")

    def test_create_rejects_negative_and_accepts_zero_and_positive(self):
        products, variants = Product.objects.count(), ProductVariant.objects.count()
        res = self.client.post(
            PRODUCT_URL, _product_payload("Negative Rose", "-1.00"), format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("price", res.data["details"])
        self.assertEqual(Product.objects.count(), products)
        self.assertEqual(ProductVariant.objects.count(), variants)

        for name, raw, expected in (
            ("Free Rose", "0", Decimal("0.00")),
            ("Paid Rose", "12.34", Decimal("12.34")),
        ):
            with self.subTest(price=raw):
                res = self.client.post(
                    PRODUCT_URL, _product_payload(name, raw), format="json"
                )
                self.assertEqual(res.status_code, 201, res.data)
                product = Product.objects.get(name=name)
                self.assertEqual(product.variants.get().price, expected)

    def test_update_rejects_negative_and_accepts_zero_and_positive(self):
        product = self.make_product(name="Single Update", price="10.00", stock=5)
        variant = product.variants.get()
        negative_payloads = {
            "patch": {"name": "Should Not Apply", "price": "-1.00"},
            "put": _product_payload("Should Not Apply Put", "-1.00"),
        }
        for method, payload in negative_payloads.items():
            with self.subTest(method=method):
                res = getattr(self.client, method)(
                    f"{PRODUCT_URL}{product.slug}/", payload, format="json"
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertIn("price", res.data["details"])
                product.refresh_from_db()
                variant.refresh_from_db()
                self.assertEqual(product.name, "Single Update")
                self.assertEqual(variant.price, Decimal("10.00"))

        accepted = (
            ("patch", {"price": "0"}, Decimal("0.00")),
            ("put", _product_payload("Single Update", "12.34"), Decimal("12.34")),
        )
        for method, payload, expected in accepted:
            with self.subTest(method=method, price=payload["price"]):
                res = getattr(self.client, method)(
                    f"{PRODUCT_URL}{product.slug}/", payload, format="json"
                )
                self.assertEqual(res.status_code, 200, res.data)
                variant.refresh_from_db()
                self.assertEqual(variant.price, expected)

    @staticmethod
    def _variant_error(res):
        body = res.data.get("details") or res.data
        return body["variants"][0]

    def test_nested_variants_reject_negative_and_accept_zero_and_positive(self):
        products, variants = Product.objects.count(), ProductVariant.objects.count()
        res = self.client.post(
            PRODUCT_URL,
            _product_payload(
                "Negative Variant Rose",
                "10.00",
                variants=[{"name": "Default", "price": "-1.00", "stock": 1}],
            ),
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("price", self._variant_error(res))
        self.assertEqual(Product.objects.count(), products)
        self.assertEqual(ProductVariant.objects.count(), variants)

        existing = self.make_product(name="Existing Variant", price="10.00", stock=5)
        existing_variant = existing.variants.get()
        res = self.client.patch(
            f"{PRODUCT_URL}{existing.slug}/",
            {
                "name": "Should Not Apply",
                "variants": [{"name": "Default", "price": "-1.00", "stock": 10}],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("price", self._variant_error(res))
        existing.refresh_from_db()
        existing_variant.refresh_from_db()
        self.assertEqual(existing.name, "Existing Variant")
        self.assertEqual(existing_variant.price, Decimal("10.00"))
        self.assertEqual(existing.variants.count(), 1)

        res = self.client.post(
            PRODUCT_URL,
            _product_payload(
                "Allowed Variants",
                "10.00",
                variants=[
                    {"name": "Free", "price": "0", "stock": 1},
                    {"name": "Paid", "price": "12.34", "stock": 2},
                ],
            ),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        created = Product.objects.get(name="Allowed Variants")
        self.assertEqual(
            dict(created.variants.values_list("name", "price")),
            {"Free": Decimal("0.00"), "Paid": Decimal("12.34")},
        )

        res = self.client.patch(
            f"{PRODUCT_URL}{existing.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "0", "stock": 10},
                    {"name": "Second", "price": "12.34", "stock": 2},
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            dict(existing.variants.values_list("name", "price")),
            {"Default": Decimal("0.00"), "Second": Decimal("12.34")},
        )


@tag("products")
class AdminPriceValidationTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser(
            "priceadmin", "priceadmin@example.com", ADMIN_PASSWORD
        )
        self.assertTrue(
            self.client.login(username="priceadmin", password=ADMIN_PASSWORD)
        )
        self.product = Product.objects.create(
            name="Admin Price Rose",
            description="A fragrance with rose and musk notes.",
            price=Decimal("10.00"),
            size=50,
            stock=0,
            category="Floral",
        )

    def _product_add_payload(self, name, price):
        return {
            "name": name,
            "category": "Floral",
            "description": "A fragrance with rose and musk notes.",
            "price": price,
            "size": "50",
            "stock": "1",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "stock_movements-MIN_NUM_FORMS": "0",
            "stock_movements-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }

    def _product_change_payload(self, name, price):
        return {
            "name": name,
            "category": "Floral",
            "description": "A fragrance with rose and musk notes.",
            "price": price,
            "size": "50",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "_save": "Save",
        }

    def test_admin_product_forms_reject_negative_and_accept_zero_and_positive(self):
        before = Product.objects.count()
        res = self.client.post(
            "/admin/products/product/add/",
            self._product_add_payload("Negative Admin Rose", "-1.00"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("price", res.context["adminform"].form.errors)
        self.assertContains(res, NON_NEGATIVE)
        self.assertEqual(Product.objects.count(), before)

        res = self.client.post(
            f"/admin/products/product/{self.product.pk}/change/",
            self._product_change_payload("Should Not Apply", "-1.00"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("price", res.context["adminform"].form.errors)
        self.assertContains(res, NON_NEGATIVE)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, "Admin Price Rose")
        self.assertEqual(self.product.price, Decimal("10.00"))

        for name, raw, expected in (
            ("Free Admin Rose", "0", Decimal("0.00")),
            ("Paid Admin Rose", "12.34", Decimal("12.34")),
        ):
            with self.subTest(surface="add", price=raw):
                res = self.client.post(
                    "/admin/products/product/add/",
                    self._product_add_payload(name, raw),
                )
                self.assertEqual(res.status_code, 302)
                self.assertEqual(Product.objects.get(name=name).price, expected)

        for raw, expected in (("0", Decimal("0.00")), ("12.34", Decimal("12.34"))):
            with self.subTest(surface="change", price=raw):
                res = self.client.post(
                    f"/admin/products/product/{self.product.pk}/change/",
                    self._product_change_payload("Admin Price Rose", raw),
                )
                self.assertEqual(res.status_code, 302)
                self.product.refresh_from_db()
                self.assertEqual(self.product.price, expected)

    def _variant_payload(self, variant=None, *, name="Variant", sku="VAR-1", price):
        return {
            "product": self.product.pk,
            "name": name if variant is None else variant.name,
            "sku": sku if variant is None else variant.sku,
            "price": price,
            "is_active": "on",
            "_save": "Save",
        }

    def test_admin_variant_forms_reject_negative_and_accept_zero_and_positive(self):
        before = ProductVariant.objects.count()
        res = self.client.post(
            "/admin/products/productvariant/add/",
            self._variant_payload(name="Negative Variant", sku="NEG-1", price="-1.00"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("price", res.context["adminform"].form.errors)
        self.assertContains(res, NON_NEGATIVE)
        self.assertEqual(ProductVariant.objects.count(), before)
        self.assertFalse(ProductVariant.objects.filter(sku="NEG-1").exists())

        variant = ProductVariant.objects.create(
            product=self.product,
            name="Existing Variant",
            sku="VAR-0",
            price=Decimal("10.00"),
            stock=1,
        )
        res = self.client.post(
            f"/admin/products/productvariant/{variant.pk}/change/",
            self._variant_payload(variant, price="-1.00"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("price", res.context["adminform"].form.errors)
        self.assertContains(res, NON_NEGATIVE)
        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("10.00"))

        for name, sku, raw, expected in (
            ("Free Variant", "FREE-1", "0", Decimal("0.00")),
            ("Paid Variant", "PAID-1", "12.34", Decimal("12.34")),
        ):
            with self.subTest(surface="add", price=raw):
                res = self.client.post(
                    "/admin/products/productvariant/add/",
                    self._variant_payload(name=name, sku=sku, price=raw),
                )
                self.assertEqual(res.status_code, 302)
                self.assertEqual(ProductVariant.objects.get(sku=sku).price, expected)

        for raw, expected in (("0", Decimal("0.00")), ("12.34", Decimal("12.34"))):
            with self.subTest(surface="change", price=raw):
                res = self.client.post(
                    f"/admin/products/productvariant/{variant.pk}/change/",
                    self._variant_payload(variant, price=raw),
                )
                self.assertEqual(res.status_code, 302)
                variant.refresh_from_db()
                self.assertEqual(variant.price, expected)
