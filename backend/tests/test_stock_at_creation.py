from django.contrib.auth.models import Group, User
from django.test import tag

from common.roles import ROLE_CATALOGUE
from common.testing import ApiTestCase
from products.models import Product, StockMovement

TEST_PASSWORD = "S3cure-Passphrase!"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


@tag("e2e")
class ApiStockAtCreationTests(ApiTestCase):
    def setUp(self):
        self.scribe = make_role_user(ROLE_CATALOGUE, "opening-scribe")
        self.client = self.fresh_client()
        self.api_login("opening-scribe", client=self.client)

    def _variant(self, **overrides):
        variant = {"name": "30 ml", "price": "10.00"}
        variant.update(overrides)
        return variant

    def _payload(self, name, variant):
        return {
            "name": name,
            "description": "Created with an opening balance.",
            "category": "Floral",
            "variants": [variant],
        }

    def test_api_create_persists_the_opening_stock_on_the_variant(self):
        res = self.client.post(
            "/api/v1/store/products/",
            self._payload("Opening Rose", self._variant(stock=7)),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["stock"], 7)
        self.assertEqual(res.data["variants"][0]["stock"], 7)
        created = Product.objects.get(name="Opening Rose")
        self.assertEqual(created.variants.get().stock, 7)
        self.assertEqual(created.sellable_stock(), 7)
        # Creation is the opening balance: it never lands a ledger row.
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_api_create_persists_zero_and_large_counts(self):
        for stock in (0, 1234):
            with self.subTest(stock=stock):
                name = f"Edge Opening {stock}"
                res = self.client.post(
                    "/api/v1/store/products/",
                    self._payload(name, self._variant(stock=stock)),
                    format="json",
                )
                self.assertEqual(res.status_code, 201, res.data)
                self.assertEqual(res.data["stock"], stock)
                created = Product.objects.get(name=name)
                self.assertEqual(created.variants.get().stock, stock)
                self.assertEqual(created.sellable_stock(), stock)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_api_create_without_a_stock_field_keeps_the_model_default(self):
        res = self.client.post(
            "/api/v1/store/products/",
            self._payload("No Stock Given", self._variant()),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["stock"], 0)
        self.assertEqual(res.data["variants"][0]["stock"], 0)
        self.assertEqual(
            Product.objects.get(name="No Stock Given").variants.get().stock, 0
        )

    def test_api_create_rejects_product_level_stock(self):
        # Stock is variant authority: a product-level ``stock`` is a 400 that
        # creates nothing, never a silent write.
        payload = self._payload("Legacy Stock Rose", self._variant(stock=7))
        payload["stock"] = 7
        res = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["details"]["stock"],
            ["This field is not accepted on the product; set it on a variant."],
        )
        self.assertFalse(Product.objects.filter(name="Legacy Stock Rose").exists())


@tag("e2e")
class AdminStockAtCreationTests(ApiTestCase):
    def setUp(self):
        # The superuser bypass renders the whole product form; the role-gated
        # capability hooks are pinned elsewhere.
        self.root = User.objects.create_superuser(
            "opening-catalogue", "opening-catalogue@example.com", TEST_PASSWORD
        )
        self.client.force_login(self.root)

    def _payload(self, name, stock=None):
        payload = {
            "name": name,
            "category": "Floral",
            "description": "Added through the admin with an opening balance.",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "stock_movements-MIN_NUM_FORMS": "0",
            "stock_movements-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }
        if stock is not None:
            payload["stock"] = str(stock)
        return payload

    def _variant_management(self, **overrides):
        payload = {
            "variants-TOTAL_FORMS": "1",
            "variants-INITIAL_FORMS": "0",
            "variants-MIN_NUM_FORMS": "0",
            "variants-MAX_NUM_FORMS": "1000",
            "variants-0-name": "30 ml",
            "variants-0-sku": "ADMIN-OPEN-30",
            "variants-0-price": "10.00",
            "variants-0-size_value": "30.00",
            "variants-0-size_unit": "ml",
            "variants-0-weight_grams": "80",
            "variants-0-is_active": "on",
            "variants-0-position": "0",
        }
        payload.update(overrides)
        return payload

    def test_add_form_offers_no_stock_input(self):
        res = self.client.get("/admin/products/product/add/")
        self.assertEqual(res.status_code, 200)
        # Neither the product nor its variant inline carries a stock field:
        # inventory is a ledger action, not a creation field.
        self.assertNotContains(res, 'name="stock"')
        self.assertNotContains(res, 'name="variants-0-stock"')
        self.assertNotContains(res, 'name="variants-__prefix__-stock"')
        self.assertContains(res, 'name="variants-0-price"')

    def test_admin_add_with_variant_starts_the_variant_at_zero_stock(self):
        res = self.client.post(
            "/admin/products/product/add/",
            self._payload("Admin Opening", 17) | self._variant_management(),
        )
        self.assertEqual(res.status_code, 302)
        created = Product.objects.get(name="Admin Opening")
        variant = created.variants.get()
        self.assertEqual(variant.name, "30 ml")
        # The posted product-level stock lands nowhere: the form has no such
        # field and the new variant keeps the model default opening balance.
        self.assertEqual(variant.stock, 0)
        self.assertEqual(created.variants.get().stock, 0)
        self.assertEqual(created.sellable_stock(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)
