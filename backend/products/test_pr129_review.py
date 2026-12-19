from decimal import Decimal

from django.contrib.auth.models import User
from django.test import tag

from common.roles import ROLE_CATALOGUE, sync_role_groups
from common.testing import ApiTestCase
from products.models import Product, StockMovement
from products.views import _catalogue_queryset


def make_legacy_product(*, name="Legacy Musk", price="12.34", stock=7):
    """Create the pre-variant-authority shape: no ProductVariant rows."""
    return Product.objects.create(
        name=name,
        description="A legacy catalogue row with no variant children.",
        price=Decimal(price),
        size=50,
        stock=stock,
        category="Floral",
    )


@tag("products")
class VariantlessLegacyReadTests(ApiTestCase):
    def setUp(self):
        self.product = make_legacy_product()

    def test_public_list_detail_and_price_filters_use_legacy_columns(self):
        res = self.client.get("/api/v1/store/products/")

        self.assertEqual(res.status_code, 200, res.data)
        row = next(
            (item for item in res.data["results"] if item["slug"] == self.product.slug),
            None,
        )
        self.assertIsNotNone(row, "variantless product missing from catalogue")
        self.assertEqual(row["price"], "12.34")
        self.assertEqual(row["stock"], 7)
        self.assertTrue(row["in_stock"])
        self.assertEqual(row["variant_count"], 0)
        self.assertEqual(row["variants"], [])

        filtered = self.client.get(
            "/api/v1/store/products/", {"min_price": "12", "max_price": "13"}
        )
        self.assertEqual(filtered.status_code, 200, filtered.data)
        self.assertEqual(
            [item["slug"] for item in filtered.data["results"]],
            [self.product.slug],
        )

        detail = self.client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["price"], "12.34")
        self.assertEqual(detail.data["stock"], 7)
        self.assertTrue(detail.data["in_stock"])
        self.assertEqual(detail.data["variant_count"], 0)
        self.assertEqual(detail.data["variants"], [])

    def test_catalogue_hides_all_inactive_variants_but_keeps_legacy_rows(self):
        inactive = self.make_product(
            name="Inactive Variant Only", price="9.00", stock=1
        )
        self.update_variants(inactive, is_active=False)

        res = self.client.get("/api/v1/store/products/")

        self.assertEqual(res.status_code, 200, res.data)
        slugs = {item["slug"] for item in res.data["results"]}
        self.assertIn(self.product.slug, slugs)
        self.assertNotIn(inactive.slug, slugs)

    def test_from_price_uses_legacy_price_or_min_active_variant_price(self):
        variant_product = self.make_product(
            name="Variant Price Authority", price="99.00", stock=10
        )
        self.make_variant(product=variant_product, name="Mid", price="15.00")
        self.make_variant(product=variant_product, name="Low", price="9.00")
        self.make_variant(
            product=variant_product,
            name="Retired Low",
            price="1.00",
            is_active=False,
        )
        Product.objects.filter(pk=variant_product.pk).update(price=Decimal("77.00"))

        prices = {row.slug: row.from_price for row in _catalogue_queryset()}

        self.assertIn(self.product.slug, prices)
        self.assertIn(variant_product.slug, prices)
        self.assertEqual(prices[self.product.slug], Decimal("12.34"))
        self.assertEqual(prices[variant_product.slug], Decimal("9.00"))

    def test_cart_and_checkout_agree_with_the_legacy_columns(self):
        self.make_user("legacy-buyer")
        self.api_login("legacy-buyer")

        self.seed_session_cart([(self.product, 2)])
        cart = self.client.get("/api/v1/store/cart/")

        self.assertEqual(cart.status_code, 200, cart.data)
        line = cart.data["items"][0]
        self.assertEqual(line["product"]["price"], "12.34")
        self.assertEqual(line["product"]["stock"], 7)
        self.assertTrue(line["product"]["in_stock"])

        checkout = self.checkout()

        self.assertEqual(checkout.status_code, 201, checkout.data)
        item = checkout.data["items"][0]
        self.assertEqual(item["product_name"], self.product.name)
        self.assertEqual(item["price"], "12.34")
        self.assertEqual(item["quantity"], 2)
        self.assertEqual(item["subtotal"], "24.68")


@tag("products")
class VariantStockWritePermissionTests(ApiTestCase):
    def setUp(self):
        groups = sync_role_groups()
        self.catalogue = User.objects.create_user(
            "catalogue-editor",
            "catalogue-editor@example.com",
            "S3cure-Passphrase!",
            is_staff=True,
        )
        self.catalogue.groups.add(groups[ROLE_CATALOGUE])
        self.product = self.make_product(name="Guarded Rose", price="10.00", stock=10)
        self.api_login("catalogue-editor")

    def test_stock_change_without_inventory_adjust_is_refused_atomically(self):
        # A catalogue editor may still replace the variant set when the
        # aggregate stock (the sellable quantity) does not move.
        same_stock = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 10}]},
            format="json",
        )
        self.assertEqual(same_stock.status_code, 200, same_stock.data)
        self.assertEqual(StockMovement.objects.count(), 0)

        for requested in (11, 9):
            with self.subTest(requested=requested):
                res = self.client.patch(
                    f"/api/v1/store/products/{self.product.slug}/",
                    {
                        "variants": [
                            {
                                "name": "Default",
                                "price": "10.00",
                                "stock": requested,
                            }
                        ]
                    },
                    format="json",
                )

                self.assertEqual(res.status_code, 403, res.data)
                self.product.refresh_from_db()
                self.assertEqual(self.product.stock, 10)
                self.assertEqual(self.product.variants.get().stock, 10)
                self.assertEqual(StockMovement.objects.count(), 0)

    def test_authorized_variant_stock_change_uses_the_ledger(self):
        self.make_staff()
        self.api_login("staff")

        res = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "10.00", "stock": 12},
                    {"name": "Large", "price": "20.00", "stock": 3},
                ]
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "10.00")
        self.assertEqual(res.data["stock"], 15)
        self.product.refresh_from_db()
        # Post-flip: no legacy write-through — the column stays frozen
        # at its creation value while the variant rows carry 15.
        self.assertEqual(self.product.stock, 10)
        self.assertEqual(
            {variant.name: variant.stock for variant in self.product.variants.all()},
            {"Default": 12, "Large": 3},
        )

        self.assertEqual(StockMovement.objects.count(), 1)
        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.delta, 5)
        self.assertEqual(movement.stock_after, 15)
        self.assertEqual(movement.reason, StockMovement.Reason.CORRECTION)
        self.assertEqual(movement.note, "catalogue variant replacement")
        self.assertEqual(movement.created_by.username, "staff")

        reduced = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "10.00", "stock": 1},
                    {"name": "Large", "price": "20.00", "stock": 3},
                ]
            },
            format="json",
        )

        self.assertEqual(reduced.status_code, 200, reduced.data)
        self.assertEqual(reduced.data["stock"], 4)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)
        decrease = StockMovement.objects.get(product=self.product, delta=-11)
        self.assertEqual(decrease.stock_after, 4)
        self.assertEqual(decrease.created_by.username, "staff")

        # Creation is the opening balance: explicit variants still must not
        # mint a ledger row.
        created = self.client.post(
            "/api/v1/store/products/",
            {
                "name": "Opening Variants",
                "description": "Opening balance through nested variants.",
                "price": "10.00",
                "size": 50,
                "stock": 9,
                "category": "Floral",
                "variants": [
                    {"name": "Small", "price": "5.00", "stock": 2},
                    {"name": "Large", "price": "7.00", "stock": 3},
                ],
            },
            format="json",
        )

        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["stock"], 5)
        opening = Product.objects.get(slug=created.data["slug"])
        # Post-flip: opening variants carry 5; the legacy column keeps
        # the submitted opening value (9) and is never written through.
        self.assertEqual(opening.stock, 9)
        self.assertEqual(StockMovement.objects.filter(product=opening).count(), 0)
