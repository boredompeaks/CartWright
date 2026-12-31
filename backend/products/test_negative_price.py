from decimal import Decimal

from django.contrib.auth.models import User
from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, ProductVariant
from products.serializers import BulkPriceItemSerializer

ADMIN_PASSWORD = "S3cure-Passphrase!"
PRODUCT_URL = "/api/v1/store/products/"
NON_NEGATIVE = "Ensure this value is greater than or equal to 0."
PRODUCT_FIELD = "This field is not accepted on the product; set it on a variant."
ENVELOPE = {"error": "Validation failed.", "code": "validation_error"}


def _base_payload(name, **extra):
    payload = {
        "name": name,
        "description": "Rose.",
        "category": "Floral",
        "variants": [{"name": "Default", "price": "10.00", "stock": 1}],
    }
    payload.update(extra)
    return payload


def _variant_payload(name, price, **extra):
    payload = {"name": name, "price": price, "stock": 1}
    payload.update(extra)
    return payload


def _counts():
    return Product.objects.count(), ProductVariant.objects.count()


def _assert_product_field_error(case, res, fields):
    case.assertEqual(res.status_code, 400)
    case.assertEqual(
        res.data,
        {**ENVELOPE, "details": {field: [PRODUCT_FIELD] for field in fields}},
    )


def _assert_nested_price_error(case, res):
    case.assertEqual(res.status_code, 400)
    case.assertEqual(res.data, {"variants": {0: {"price": [NON_NEGATIVE]}}})


@tag("products")
class ProductPriceValidationTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")

    def test_product_level_price_size_stock_rejected(self):
        before = _counts()
        for key, value in (("price", "10.00"), ("size", 50), ("stock", 1)):
            with self.subTest(field=key):
                payload = _base_payload(f"Forbidden {key}")
                payload[key] = value
                res = self.client.post(PRODUCT_URL, payload, format="json")
                _assert_product_field_error(self, res, (key,))
        self.assertEqual(_counts(), before)

    def test_create_price_validation(self):
        before = _counts()
        res = self.client.post(
            PRODUCT_URL,
            _base_payload(
                "Negative Rose",
                variants=[_variant_payload("Default", "-1.00")],
            ),
            format="json",
        )
        _assert_nested_price_error(self, res)
        self.assertEqual(_counts(), before)
        for name, raw, expected in (
            ("Free Rose", "0", Decimal("0.00")),
            ("Paid Rose", "12.34", Decimal("12.34")),
        ):
            res = self.client.post(
                PRODUCT_URL,
                _base_payload(
                    name,
                    variants=[_variant_payload("Default", raw)],
                ),
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            self.assertEqual(
                Product.objects.get(name=name).variants.get().price, expected
            )

    def test_update_price_validation(self):
        product = self.make_product(name="Single Update", price="10.00", stock=5)
        variant = product.variants.get()
        for method, payload in (
            (
                "patch",
                {
                    "name": "Should Not Apply",
                    "variants": [_variant_payload("Default", "-1.00", stock=5)],
                },
            ),
            (
                "put",
                _base_payload(
                    "Should Not Apply Put",
                    variants=[_variant_payload("Default", "-1.00", stock=5)],
                ),
            ),
        ):
            res = getattr(self.client, method)(
                f"{PRODUCT_URL}{product.slug}/", payload, format="json"
            )
            _assert_nested_price_error(self, res)
            product.refresh_from_db()
            variant.refresh_from_db()
            self.assertEqual(product.name, "Single Update")
            self.assertEqual(variant.price, Decimal("10.00"))

    def test_nested_variants_price_validation(self):
        before = _counts()
        res = self.client.post(
            PRODUCT_URL,
            _base_payload(
                "Negative Variant Rose",
                variants=[_variant_payload("Default", "-1.00")],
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
                "variants": [_variant_payload("Default", "-1.00", stock=10)],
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
            _base_payload(
                "Allowed Variants",
                variants=[
                    _variant_payload("Free", "0"),
                    _variant_payload("Paid", "12.34", stock=2),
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
            name="Admin Price Rose",
            description="Rose.",
            category="Floral",
            price=Decimal("10.00"),
            size=50,
            stock=0,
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
