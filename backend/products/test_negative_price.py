from decimal import Decimal

from django.contrib.auth.models import User
from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, ProductVariant
from products.serializers import BulkPriceItemSerializer

ADMIN_PASSWORD = "S3cure-Passphrase!"
PRODUCT_URL = "/api/v1/store/products/"
NON_NEGATIVE = "Ensure this value is greater than or equal to 0."
ENVELOPE = {"error": "Validation failed.", "code": "validation_error"}


def _product_payload(name, price, **extra):
    payload = {
        "name": name,
        "description": "Rose.",
        "price": price,
        "size": 50,
        "stock": 1,
        "category": "Floral",
    }
    payload.update(extra)
    return payload


def _counts():
    return Product.objects.count(), ProductVariant.objects.count()


def _assert_price_error(case, res, details):
    case.assertEqual(res.status_code, 400)
    case.assertEqual(res.data, {**ENVELOPE, "details": details})


def _assert_nested_price_error(case, res):
    case.assertEqual(res.status_code, 400)
    case.assertEqual(res.data, {"variants": {0: {"price": [NON_NEGATIVE]}}})


@tag("products")
class ProductPriceValidationTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")

    def test_create_price_validation(self):
        before = _counts()
        res = self.client.post(
            PRODUCT_URL, _product_payload("Negative Rose", "-1.00"), format="json"
        )
        _assert_price_error(self, res, {"price": [NON_NEGATIVE]})
        self.assertEqual(_counts(), before)
        for name, raw, expected in (
            ("Free Rose", "0", Decimal("0.00")),
            ("Paid Rose", "12.34", Decimal("12.34")),
        ):
            res = self.client.post(
                PRODUCT_URL, _product_payload(name, raw), format="json"
            )
            self.assertEqual(res.status_code, 201, res.data)
            self.assertEqual(
                Product.objects.get(name=name).variants.get().price, expected
            )

    def test_update_price_validation(self):
        product = self.make_product(name="Single Update", price="10.00", stock=5)
        variant = product.variants.get()
        for method, payload in (
            ("patch", {"name": "Should Not Apply", "price": "-1.00"}),
            ("put", _product_payload("Should Not Apply Put", "-1.00")),
        ):
            res = getattr(self.client, method)(
                f"{PRODUCT_URL}{product.slug}/", payload, format="json"
            )
            _assert_price_error(self, res, {"price": [NON_NEGATIVE]})
            product.refresh_from_db()
            variant.refresh_from_db()
            self.assertEqual(product.name, "Single Update")
            self.assertEqual(variant.price, Decimal("10.00"))

    def test_nested_variants_price_validation(self):
        before = _counts()
        res = self.client.post(
            PRODUCT_URL,
            _product_payload(
                "Negative Variant Rose",
                "10.00",
                variants=[{"name": "Default", "price": "-1.00", "stock": 1}],
            ),
            format="json",
        )
        _assert_nested_price_error(self, res)
        self.assertEqual(_counts(), before)
        existing = self.make_product(name="Existing Variant", price="10.00", stock=5)
        variant = existing.variants.get()
        res = self.client.patch(
            f"{PRODUCT_URL}{existing.slug}/",
            {
                "name": "Should Not Apply",
                "variants": [{"name": "Default", "price": "-1.00", "stock": 10}],
            },
            format="json",
        )
        _assert_nested_price_error(self, res)
        existing.refresh_from_db()
        variant.refresh_from_db()
        self.assertEqual(
            (existing.name, variant.price, existing.variants.count()),
            ("Existing Variant", Decimal("10.00"), 1),
        )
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


@tag("products")
class AdminPriceValidationTests(ApiTestCase):
    def setUp(self):
        admin = User.objects.create_superuser(
            "priceadmin", "priceadmin@example.com", ADMIN_PASSWORD
        )
        self.client.force_login(admin)
        self.product = Product.objects.create(
            **_product_payload("Admin Price Rose", "10.00", stock=0)
        )

    def _admin_payload(self, price, **overrides):
        payload = {
            "name": "Admin Price Rose",
            "category": "Floral",
            "description": "Rose.",
            "price": price,
            "size": "50",
            "stock": "1",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "product": self.product.pk,
            "sku": "VAR-1",
            "is_active": "on",
            "_save": "Save",
        }
        payload.update(overrides)
        return payload

    def _admin_post(self, path, price, **overrides):
        return self.client.post(path, self._admin_payload(price, **overrides))

    def _assert_admin_price_error(self, res):
        self.assertEqual(res.status_code, 200)
        self.assertIn("price", res.context["adminform"].form.errors)
        self.assertContains(res, NON_NEGATIVE)

    def test_product_admin_prices(self):
        before = Product.objects.count()
        for path, name in (
            (
                "/admin/products/product/add/",
                "Negative Admin Rose",
            ),
            (
                f"/admin/products/product/{self.product.pk}/change/",
                "Should Not Apply",
            ),
        ):
            res = self._admin_post(path, "-1.00", name=name)
            self._assert_admin_price_error(res)
        self.assertEqual(Product.objects.count(), before)
        self.product.refresh_from_db()
        self.assertEqual(
            (self.product.name, self.product.price),
            ("Admin Price Rose", Decimal("10.00")),
        )

    def test_variant_admin_prices(self):
        variant = self.make_variant(
            product=self.product,
            name="Existing Variant",
            sku="VAR-0",
            price="10.00",
            stock=1,
        )
        before = ProductVariant.objects.count()
        for path, overrides in (
            (
                "/admin/products/productvariant/add/",
                {"name": "Negative Variant", "sku": "NEG-1"},
            ),
            (
                f"/admin/products/productvariant/{variant.pk}/change/",
                {"name": "Existing Variant", "sku": "VAR-0"},
            ),
        ):
            res = self._admin_post(path, "-1.00", **overrides)
            self._assert_admin_price_error(res)
        self.assertEqual(ProductVariant.objects.count(), before)
        self.assertFalse(ProductVariant.objects.filter(sku="NEG-1").exists())
        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("10.00"))


@tag("products")
class BulkPriceItemPriceValidationTests(ApiTestCase):
    def test_price_validator(self):
        serializer = BulkPriceItemSerializer(data={"product_id": 1, "price": "-1"})
        self.assertFalse(serializer.is_valid())
        self.assertEqual(serializer.errors, {"price": [NON_NEGATIVE]})
        for raw in ("0", "12.34"):
            self.assertTrue(
                BulkPriceItemSerializer(data={"product_id": 1, "price": raw}).is_valid()
            )
